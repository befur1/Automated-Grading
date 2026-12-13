import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Classroom,
    ClinicPhoto,
    DailyCheck,
    Enrollment,
    Exam,
    Grade,
    NoticeTemplate,
    ParentNotice,
    Question,
    QuestionResult,
    Student,
    Submission,
    Unit,
)


def create_roster(count):
    grade = Grade.objects.create(name="중3")
    classroom = Classroom.objects.create(grade=grade, name="토요반")
    units = [
        Unit.objects.create(grade=grade, name="생태계 평형"),
        Unit.objects.create(grade=grade, name="에너지 전환"),
    ]
    students = [Student.objects.create(name=f"테스트 학생 {index}") for index in range(1, count + 1)]
    for student in students:
        Enrollment.objects.create(classroom=classroom, student=student, submission_name=student.name)
    return classroom, units, students


def student_url(exam):
    return reverse("student-exam", args=[exam.public_id])


def student_payload(browser, exam, student, answers):
    page = browser.get(student_url(exam))
    payload = {
        "token": page.context["form"].initial["token"],
        "student_name": student.name,
    }
    for start in range(0, len(answers), 5):
        group = answers[start:start + 5]
        separator = "/" if any(len(answer) > 1 for answer in group) else ""
        payload[f"answers_{start + 1}"] = separator.join(group)
    return payload


class GradingWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_assistants", verbosity=0)
        cls.classroom, cls.units, cls.students = create_roster(4)
        cls.assistant = get_user_model().objects.create_user(
            "assistant", password="Integration-test-pass123!", is_staff=True
        )
        cls.assistant.groups.add(Group.objects.get(name="조교"))

    def setUp(self):
        self.staff = Client()
        self.assertTrue(self.staff.login(username="assistant", password="Integration-test-pass123!"))

    def create_draft(self, count, title="과학 단원평가"):
        response = self.staff.post(reverse("new-exam"), {
            "classroom": self.classroom.pk, "title": title, "question_count": count,
        })
        exam = Exam.objects.latest("pk")
        self.assertRedirects(response, reverse("review-exam", args=[exam.pk]))
        return exam

    def publish(self, exam, answers, unit_pattern=None):
        units = unit_pattern or [self.units[0]] * len(answers)
        payload = {"version": exam.review_version, "action": "publish"}
        for number, (answer, unit) in enumerate(zip(answers, units, strict=True), start=1):
            payload[f"answer_{number}"] = answer
            payload[f"unit_{number}"] = unit.pk
        response = self.staff.post(reverse("review-exam", args=[exam.pk]), payload)
        self.assertRedirects(response, reverse("exam-results", args=[exam.pk]))
        exam.refresh_from_db()
        return exam

    def submit(self, exam, student, answers):
        browser = Client()
        payload = student_payload(browser, exam, student, answers)
        response = browser.post(student_url(exam), payload)
        self.assertEqual(response.status_code, 200)
        return response

    def test_staff_access_control_and_draft_visibility(self):
        exam = self.create_draft(3)
        review = reverse("review-exam", args=[exam.pk])
        anonymous = Client()
        self.assertEqual(anonymous.get(student_url(exam)).status_code, 404)
        self.assertRedirects(anonymous.get(review), f"/login/?next={review}")
        self.assertEqual(anonymous.get(reverse("student-detail", args=[self.students[0].pk])).status_code, 302)
        user = get_user_model().objects.create_user("without-permission", is_staff=True)
        anonymous.force_login(user)
        self.assertEqual(anonymous.get(review).status_code, 403)
        self.assertEqual(anonymous.post(
            reverse("extract-document", args=[exam.pk, "answers"])
        ).status_code, 403)
        self.assertEqual(self.staff.get(reverse("admin:grading_enrollment_changelist")).status_code, 200)
        self.assertEqual(self.staff.get(reverse("admin:auth_user_changelist")).status_code, 403)

    def test_roster_import_shows_schools_and_preserves_existing_enrollments(self):
        student = self.students[0]
        existing = Enrollment.objects.get(student=student)
        existing.active = False
        existing.save(update_fields=["active"])
        header = "학년,반,이름,학교,재원\n"
        rows = (
            f"중3,토요반,{student.name},테스트중,재원\n"
            "고1,일요반,신규 학생,테스트고,비재원\n"
            "고1,일요반,학교 미기재,,재원\n"
        )
        with TemporaryDirectory() as directory:
            source = Path(directory) / "roster.csv"
            source.write_text(header + rows, encoding="utf-8-sig")
            call_command("import_roster", source, dry_run=True, stdout=StringIO())
            self.assertFalse(Classroom.objects.filter(name="일요반").exists())
            call_command("import_roster", source, stdout=StringIO())
            call_command("import_roster", source, stdout=StringIO())

            source.write_text(
                header + "고1,일요반,저장되면 안 되는 학생,,재원\n"
                f"중3,토요반,{student.name},다른학교,재원\n",
                encoding="utf-8",
            )
            with self.assertRaisesMessage(CommandError, "기존 반별 명단과 이름 또는 학교가 다릅니다"):
                call_command("import_roster", source, stdout=StringIO())

        self.assertFalse(Student.objects.filter(name="저장되면 안 되는 학생").exists())
        self.assertFalse(Enrollment.objects.get(pk=existing.pk).active)
        self.assertEqual(Enrollment.objects.filter(classroom__name="일요반").count(), 2)
        self.assertFalse(Enrollment.objects.get(student__name="신규 학생").active)
        self.assertEqual(Student.objects.get(name="학교 미기재").school, "")
        listing = self.staff.get(reverse("student-list"), {"q": "테스트중"})
        self.assertEqual(list(listing.context["students"]), [student])
        self.assertContains(listing, "테스트중")
        self.assertContains(self.staff.get(reverse("student-detail", args=[student.pk])), "테스트중")
        self.assertContains(self.staff.get(reverse("admin:grading_student_add")), 'name="school"')

    def test_dashboard_shows_seven_days_of_submissions_and_filters_the_exam_list(self):
        self.create_draft(1, "검수 중인 시험")
        exam = self.publish(self.create_draft(1, "접수 중인 시험"), ["1"])
        for student in self.students[:3]:
            self.submit(exam, student, ["1"])

        now = timezone.now()
        exam.submissions.filter(student=self.students[0]).update(submitted_at=now - timedelta(days=7))
        exam.submissions.filter(student=self.students[1]).update(submitted_at=now - timedelta(days=6))

        page = self.staff.get(reverse("dashboard"), {"status": "open"})
        self.assertEqual(page.status_code, 200)
        self.assertEqual([session.pk for session in page.context["exams"]], [exam.pk])
        self.assertEqual(page.context["exam_count"], 2)
        self.assertEqual(page.context["submission_count"], 3)
        self.assertEqual(page.context["activity_count"], 2)
        self.assertEqual([point["total"] for point in page.context["activity"]], [1, 0, 0, 0, 0, 0, 1])

    def test_dashboard_sorts_exams_by_registration_date_and_preserves_status_filter(self):
        recent = self.publish(self.create_draft(1, "최근 시험"), ["1"])
        draft = self.create_draft(1, "초안 시험")
        older = self.publish(self.create_draft(1, "이전 시험"), ["1"])
        Exam.objects.filter(pk=older.pk).update(created_at=recent.created_at - timedelta(days=1))
        dashboard = reverse("dashboard")

        newest = self.staff.get(dashboard)
        self.assertEqual(newest.context["exams"], [draft, recent, older])
        self.assertContains(newest, 'aria-sort="descending"')
        self.assertContains(newest, 'href="?sort=oldest#exam-list"')

        filtered = self.staff.get(dashboard, {"status": "open"})
        self.assertContains(filtered, 'href="?status=open&amp;sort=oldest#exam-list"')
        oldest = self.staff.get(dashboard, {"status": "open", "sort": "oldest"})
        self.assertEqual(oldest.context["exams"], [older, recent])
        self.assertContains(oldest, 'aria-sort="ascending"')
        self.assertContains(oldest, 'href="?status=open&amp;sort=newest#exam-list"')
        self.assertContains(oldest, 'href="?status=draft&amp;sort=oldest#exam-list"')
        self.assertContains(oldest, 'href="?sort=oldest#exam-list"')

    @override_settings(
        LINER_API_KEY="integration-fixture-key",
        LINER_API_BASE_URL="https://platform.liner.com/api/v1",
        LINER_MODEL="liner-gemini-router",
    )
    def test_upload_checks_merge_with_manual_review_and_prevent_stale_save(self):
        exam = self.create_draft(4)
        review = reverse("review-exam", args=[exam.pk])
        answer_url = reverse("extract-document", args=[exam.pk, "answers"])
        unit_url = reverse("extract-document", args=[exam.pk, "units"])
        response = self.staff.post(answer_url, {"document": SimpleUploadedFile("bad.pdf", b"invalid")})
        self.assertEqual(response.status_code, 422)

        secured_staff = Client(enforce_csrf_checks=True)
        secured_staff.force_login(self.assistant)
        page = secured_staff.get(review)
        self.assertEqual(page.content.count(b'name="csrfmiddlewaretoken"'), 4)
        csrf_cookie = secured_staff.cookies["csrftoken"].value
        answer_file = SimpleUploadedFile("key.pdf", b"%PDF-1.4\nfixture", "application/pdf")
        answer_rows = [{"number": 1, "value": "③"}, {"number": 2, "value": "31"},
                       {"number": 2, "value": "2"}, {"number": 4, "value": "6"},
                       {"number": 5, "value": "1"}]
        with patch("grading.extraction.urlopen") as transport:
            transport.return_value.__enter__.return_value.read.return_value = provider_result(answer_rows)
            response = secured_staff.post(answer_url, {"document": answer_file}, HTTP_X_CSRFTOKEN=csrf_cookie)
            request = transport.call_args.args[0]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.full_url, "https://platform.liner.com/api/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer integration-fixture-key")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "liner-gemini-router")
        self.assertEqual(body["messages"][0]["content"][1]["type"], "file")
        self.assertTrue(
            body["messages"][0]["content"][1]["file"]["file_data"].startswith("data:application/pdf;base64,")
        )
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertEqual(response.json()["rows"], [{"number": 1, "value": "3"}])
        warnings = response.json()["warnings"]
        for text in ("3번 정답 누락", "2번 정답이 중복", "4번 정답이", "5번은 시험 문항"):
            self.assertTrue(any(text in warning for warning in warnings), warnings)

        unit_file = SimpleUploadedFile("units.png", b"\x89PNG\r\n\x1a\nfixture", "image/png")
        with patch("grading.extraction.urlopen") as transport:
            transport.return_value.__enter__.return_value.read.return_value = provider_result([
                {"number": 1, "value": "1. 생태계평형"},
                {"number": 2, "value": "새 단원"},
            ])
            response = self.staff.post(unit_url, {"document": unit_file})
            unit_request = transport.call_args.args[0]
        unit_body = json.loads(unit_request.data)
        self.assertEqual(unit_body["messages"][0]["content"][1]["type"], "image_url")
        self.assertTrue(
            unit_body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
        )
        self.assertEqual(response.json()["rows"], [
            {"number": 1, "value": str(self.units[0].pk)},
            {"number": 2, "value": "new", "new_unit": "새 단원"},
        ])
        self.assertFalse(Unit.objects.filter(grade=self.classroom.grade, name="새 단원").exists())

        partial = {"version": 0, "action": "publish", "answer_1": "3", "unit_1": self.units[0].pk}
        response = self.staff.post(review, partial)
        self.assertContains(response, "세션을 열려면 이 항목을 입력하세요.")
        self.assertEqual(Exam.objects.get(pk=exam.pk).status, Exam.Status.DRAFT)
        partial["action"] = "save"
        self.assertRedirects(self.staff.post(review, partial), review)
        self.assertContains(self.staff.get(review), 'value="3"')
        self.assertEqual(self.staff.post(review, partial).status_code, 409)
        exam.refresh_from_db()
        self.publish(exam, ["3", "13", "2", "1"])

    @override_settings(LINER_API_KEY="")
    def test_pasted_text_tables_can_open_an_exam_without_liner(self):
        exam = self.create_draft(3)
        review = reverse("review-exam", args=[exam.pk])
        page = self.staff.get(review)
        self.assertContains(page, 'name="table_text"', count=2)
        self.assertNotContains(page, 'type="file"')

        unit_url = reverse("extract-document", args=[exam.pk, "units"])
        units = self.staff.post(unit_url, {"table_text": (
            "\t번호\t난이도\t유형\t단원명\n"
            "\t1\t하\t객\t1. 생태계 평형\n"
            "\t2\t중\t객\t2. 에너지 전환\n"
            "\t3\t중\t객\t1. 생태계 평형\n"
        )})
        answer_url = reverse("extract-document", args=[exam.pk, "answers"])
        answers = self.staff.post(answer_url, {"table_text": "1\t③\t2\t③,①\n3번 ⑤"})
        self.assertEqual(units.json(), {"rows": [
            {"number": 1, "value": str(self.units[0].pk)},
            {"number": 2, "value": str(self.units[1].pk)},
            {"number": 3, "value": str(self.units[0].pk)},
        ], "warnings": []})
        self.assertEqual(answers.json(), {"rows": [
            {"number": 1, "value": "3"},
            {"number": 2, "value": "13"},
            {"number": 3, "value": "5"},
        ], "warnings": []})
        rejected = self.staff.post(answer_url, {"table_text": "문항 번호가 없는 자료"})
        self.assertEqual(rejected.status_code, 422)

        payload = {"version": 0, "action": "publish"}
        for prefix, response in [("unit", units), ("answer", answers)]:
            for row in response.json()["rows"]:
                payload[f"{prefix}_{row['number']}"] = row["value"]
        self.assertRedirects(self.staff.post(review, payload), reverse("exam-results", args=[exam.pk]))
        self.assertContains(self.submit(exam, self.students[0], ["3", "31", "1"]), "오답 1개")

    def test_draft_resize_preserves_review_and_registers_each_new_unit_once(self):
        exam = self.create_draft(3)
        review = reverse("review-exam", args=[exam.pk])
        units_url = reverse("extract-document", args=[exam.pk, "units"])
        grade = self.classroom.grade
        other_grade = Grade.objects.create(name="중2")
        Unit.objects.create(grade=other_grade, name="에너지 보존")
        extraction = self.staff.post(units_url, {"table_text": (
            "1\t2. 에너지 보존\n2\t에너지보존\n3\t아직 저장하지 않을 단원"
        )})
        rows = extraction.json()["rows"]
        self.assertEqual([row["value"] for row in rows], ["new", "new", "new"])
        self.assertFalse(Unit.objects.filter(grade=grade, normalized_name="에너지보존").exists())

        resize = {"version": 0, "action": "resize", "question_count": 2,
                  "answer_1": "3", "answer_2": "13", "answer_3": "9"}
        for row in rows:
            resize[f"unit_{row['number']}"] = row["value"]
            resize[f"new_unit_{row['number']}"] = row["new_unit"]
        self.assertRedirects(self.staff.post(review, resize), review)
        exam.refresh_from_db()
        unit = Unit.objects.get(grade=grade, normalized_name="에너지보존")
        self.assertEqual(unit.name, "에너지 보존")
        self.assertFalse(Unit.objects.filter(name="아직 저장하지 않을 단원").exists())
        self.assertEqual(exam.question_count, 2)
        self.assertEqual(list(exam.questions.values_list("number", "answer", "unit_id")), [
            (1, "3", unit.pk), (2, "13", unit.pk),
        ])

        grow = {"version": exam.review_version, "action": "resize", "question_count": 4}
        self.assertRedirects(self.staff.post(review, grow), review)
        self.assertEqual(self.staff.post(review, grow).status_code, 409)
        exam.refresh_from_db()
        self.assertEqual(exam.question_count, 4)
        self.assertEqual(list(exam.questions.values_list("number", "answer", "unit_id")), [
            (1, "3", unit.pk), (2, "13", unit.pk), (3, "", None), (4, "", None),
        ])

        self.publish(exam, ["3", "13", "1", "4"], [unit] * 4)
        self.assertContains(self.submit(exam, self.students[0], ["3", "31", "1", "4"]), "오답 0개")
        self.assertContains(
            self.staff.post(review, {"version": exam.review_version, "action": "resize", "question_count": 3}),
            "제출된 답안이 있으면 문항 수를 변경할 수 없습니다.",
        )
        self.assertEqual(Exam.objects.get(pk=exam.pk).question_count, 4)

    def test_public_grading_is_idempotent_and_close_preserves_results(self):
        exam = self.publish(self.create_draft(6), ["1", "13", "5", "2", "4", "1"])
        browser = Client()
        page = browser.get(student_url(exam))
        self.assertContains(page, "1–5번")
        self.assertContains(page, "6번")
        self.assertNotContains(page, "생태계 평형")
        self.assertIn("no-store", page["Cache-Control"])

        payload = student_payload(browser, exam, self.students[0], ["1", "31", "0", "2", "3", "1"])
        invalid = browser.post(student_url(exam), dict(payload, answers_1="1/11/0/2/3"))
        self.assertContains(invalid, "중복 없이", status_code=400)
        self.assertEqual(Submission.objects.count(), 0)
        mismatch = browser.post(student_url(exam), dict(payload, student_name="없는 학생"))
        self.assertContains(mismatch, "반 명단과", status_code=409)
        result = browser.post(student_url(exam), payload)
        self.assertContains(result, "오답 2개")
        self.assertNotContains(result, self.students[0].name)
        self.assertNotContains(result, "생태계 평형")
        self.assertEqual(result.context["results"], [(1, True), (2, True), (3, False),
                                                      (4, True), (5, False), (6, True)])
        self.assertContains(browser.post(student_url(exam), payload), "오답 2개")
        enrollment = Enrollment.objects.get(student=self.students[0])
        enrollment.submission_name = "변경된 제출 이름"
        enrollment.save(update_fields=["submission_name"])
        self.assertContains(browser.post(student_url(exam), payload), "오답 2개")
        self.assertContains(self.staff.get(reverse("exam-results", args=[exam.pk])), self.students[0].name)
        changed = browser.post(student_url(exam), dict(payload, answers_1="1/31/5/2/3"))
        self.assertContains(changed, "양식은 이미 제출", status_code=409)

        second_browser = Client()
        new_payload = student_payload(second_browser, exam, self.students[0], ["1"] * 6)
        new_payload["student_name"] = enrollment.submission_name
        self.assertContains(second_browser.post(student_url(exam), new_payload), "이미 제출된 답안", status_code=409)
        new_payload["student_name"] = self.students[1].name
        self.staff.post(reverse("close-exam", args=[exam.pk]))
        self.assertContains(second_browser.get(student_url(exam)), "답안 접수가 마감")
        self.assertContains(second_browser.post(student_url(exam), new_payload), "답안 접수가 마감", status_code=409)
        self.assertContains(browser.post(student_url(exam), payload), "오답 2개")
        self.assertEqual(Submission.objects.count(), 1)
        review_response = self.staff.get(reverse("review-exam", args=[exam.pk]))
        self.assertContains(review_response, "변경 사항 저장")

    def test_student_submits_five_answers_per_field_and_a_short_final_group(self):
        exam = self.publish(self.create_draft(12), list("123453412354"))
        url = student_url(exam)
        browser = Client()
        page = browser.get(url)
        self.assertContains(page, "data-answer-group", count=3)
        self.assertContains(page, "11–12번")
        payload = {
            "student_name": self.students[0].name,
            "token": page.context["form"].initial["token"],
            "answers_1": "12345",
            "answers_6": "34123",
            "answers_11": "50",
        }

        invalid = browser.post(url, dict(payload, answers_1="1234", answers_11="504"))
        self.assertContains(invalid, "이 칸에는 5문항의 답을 입력하세요.", status_code=400)
        self.assertContains(invalid, "이 칸에는 2문항의 답을 입력하세요.", status_code=400)
        self.assertContains(invalid, 'value="34123"', status_code=400)
        self.assertFalse(Submission.objects.exists())

        result = browser.post(url, payload)
        self.assertContains(result, "오답 1개")
        self.assertEqual(result.context["results"], [(n, n != 12) for n in range(1, 13)])

    def test_open_exam_can_be_edited_and_existing_answers_are_regraded(self):
        exam = self.publish(self.create_draft(2), ["1", "2"])
        browser = Client()
        old_payload = student_payload(browser, exam, self.students[1], ["1", "2"])
        result = self.submit(exam, self.students[0], ["1", "2"])
        result_url = result.context["result_url"]
        review = reverse("review-exam", args=[exam.pk])
        payload = {
            "version": exam.review_version, "action": "save", "title": "수정한 시험",
            "answer_1": "3", "unit_1": self.units[1].pk,
            "answer_2": "2", "unit_2": self.units[0].pk,
        }
        self.assertRedirects(self.staff.post(review, payload), review)
        exam.refresh_from_db()
        self.assertEqual((exam.title, exam.status), ("수정한 시험", Exam.Status.OPEN))
        submission = Submission.objects.get(student=self.students[0], exam=exam)
        self.assertEqual(submission.wrong_count, 1)
        self.assertEqual(list(submission.results.values_list("is_correct", flat=True)), [False, True])
        self.assertEqual(self.staff.post(review, payload).status_code, 409)
        stats = self.staff.get(reverse("exam-results", args=[exam.pk]))
        self.assertEqual((stats.context["average_wrong"], stats.context["median_wrong"]), (1, 1))
        self.assertContains(Client().get(result_url), "오답 1개")
        detail = self.staff.get(reverse("student-detail", args=[self.students[0].pk]))
        self.assertEqual(detail.context["units"][0]["question__unit__name"], self.units[1].name)
        self.assertEqual(detail.context["units"][0]["wrong"], 1)
        self.assertContains(browser.post(student_url(exam), old_payload), "시험 내용이 변경", status_code=409)
        resized = dict(payload, version=exam.review_version, action="resize", question_count=3)
        self.assertContains(self.staff.post(review, resized), "문항 수를 변경할 수 없습니다.")
        self.assertEqual(Exam.objects.get(pk=exam.pk).question_count, 2)

        self.staff.post(reverse("close-exam", args=[exam.pk]))
        payload.update(version=exam.review_version, answer_1="1")
        self.assertRedirects(self.staff.post(review, payload), review)
        exam.refresh_from_db()
        self.assertEqual(exam.status, Exam.Status.CLOSED)
        self.assertContains(Client().get(result_url), "오답 0개")

    def test_empty_exam_can_be_resized_and_closed_exam_reopened(self):
        exam = self.publish(self.create_draft(1), ["1"])
        review = reverse("review-exam", args=[exam.pk])
        self.assertRedirects(self.staff.post(review, {
            "version": exam.review_version, "action": "resize", "question_count": 2,
        }), review)
        exam.refresh_from_db()
        self.assertEqual((exam.question_count, exam.status), (2, Exam.Status.DRAFT))
        self.assertEqual(Client().get(student_url(exam)).status_code, 404)
        self.publish(exam, ["1", "2"])
        self.staff.post(reverse("close-exam", args=[exam.pk]))
        reopen = reverse("reopen-exam", args=[exam.pk])
        self.assertContains(self.staff.get(reverse("exam-results", args=[exam.pk])), "접수 재개")
        self.assertEqual(self.staff.get(reopen).status_code, 405)
        self.assertRedirects(
            self.staff.post(reopen, {"version": exam.review_version}),
            reverse("exam-results", args=[exam.pk]),
        )
        exam.refresh_from_db()
        self.assertEqual(exam.status, Exam.Status.OPEN)
        self.assertIsNone(exam.closed_at)
        untouched = self.publish(self.create_draft(1), ["1"])
        unchanged_size = reverse("review-exam", args=[untouched.pk])
        self.assertRedirects(self.staff.post(unchanged_size, {
            "version": untouched.review_version, "action": "resize", "question_count": 1,
            "answer_1": "", "unit_1": "",
        }), unchanged_size)
        untouched.refresh_from_db()
        self.assertEqual(untouched.status, Exam.Status.DRAFT)

    def test_reopening_exam_preserves_results_and_accepts_new_submissions(self):
        exam = self.publish(self.create_draft(2), ["1", "2"])
        result_url = self.submit(exam, self.students[0], ["1", "3"]).context["result_url"]
        results = reverse("exam-results", args=[exam.pk])
        self.assertRedirects(self.staff.post(reverse("close-exam", args=[exam.pk])), results)
        self.assertContains(self.staff.get(results), "접수 재개")
        self.assertRedirects(self.staff.post(reverse("reopen-exam", args=[exam.pk]), {
            "version": exam.review_version,
        }), results)

        self.assertContains(Client().get(result_url), "오답 1개")
        browser = Client()
        duplicate = student_payload(browser, exam, self.students[0], ["1", "2"])
        self.assertContains(browser.post(student_url(exam), duplicate), "이미 제출된 답안", status_code=409)
        self.submit(exam, self.students[1], ["1", "2"])
        self.assertEqual(set(exam.submissions.values_list("student_id", "wrong_count")), {
            (self.students[0].pk, 1), (self.students[1].pk, 0),
        })

    def test_exam_deletion_checks_confirmation_and_removes_only_its_results(self):
        exam = self.publish(self.create_draft(1), ["1"])
        other = self.publish(self.create_draft(1, "유지할 시험"), ["1"])
        delete = reverse("delete-exam", args=[exam.pk])
        confirmation = self.staff.get(delete)
        self.assertContains(confirmation, "답안 0명분")
        self.assertTrue(Exam.objects.filter(pk=exam.pk).exists())
        payload = {"version": exam.review_version, "submission_count": 0}
        result = self.submit(exam, self.students[0], ["2"])
        self.submit(other, self.students[0], ["1"])
        self.assertEqual(self.staff.post(delete, payload).status_code, 409)
        self.assertEqual(Client().post(delete, payload).status_code, 302)
        unauthorized = Client()
        user = get_user_model().objects.create_user("unprivileged-session", is_staff=True)
        unauthorized.force_login(user)
        self.assertEqual(unauthorized.post(delete, payload).status_code, 403)
        self.assertRedirects(self.staff.post(delete, dict(payload, submission_count=1)), reverse("dashboard"))
        self.assertFalse(Exam.objects.filter(pk=exam.pk).exists())
        self.assertFalse(Question.objects.filter(exam_id=exam.pk).exists())
        self.assertFalse(Submission.objects.filter(exam_id=exam.pk).exists())
        self.assertEqual(Submission.objects.count(), 1)
        self.assertEqual(other.questions.count(), 1)
        self.assertEqual(Client().get(result.context["result_url"]).status_code, 404)
        self.assertEqual(Client().get(student_url(exam)).status_code, 404)
        history = self.staff.get(reverse("student-detail", args=[self.students[0].pk]))
        self.assertEqual(list(history.context["submissions"].values_list("exam_id", flat=True)), [other.pk])
        self.assertEqual(history.context["units"][0]["total"], 1)
        draft = self.create_draft(2)
        self.assertRedirects(self.staff.post(reverse("delete-exam", args=[draft.pk]), {
            "version": draft.review_version, "submission_count": 0,
        }), reverse("dashboard"))
        self.assertFalse(Question.objects.filter(exam_id=draft.pk).exists())

    def test_student_can_revisit_results_in_browser_and_with_private_link_after_closing(self):
        exam = self.publish(self.create_draft(2), ["1", "2"])
        browser = Client()
        payload = student_payload(browser, exam, self.students[0], ["1", "3"])
        submitted = browser.post(student_url(exam), payload)
        result_url = submitted.context["result_url"]
        self.assertContains(browser.get(student_url(exam)), "제출한 결과 다시 보기")
        other_browser = Client()
        self.assertNotContains(other_browser.get(student_url(exam)), "제출한 결과 다시 보기")
        self.staff.post(reverse("close-exam", args=[exam.pk]))
        self.assertContains(browser.get(student_url(exam)), "제출한 결과 다시 보기")
        result = other_browser.get(result_url)
        self.assertContains(result, "오답 1개")
        self.assertNotContains(result, self.students[0].name)
        self.assertNotContains(result, self.units[0].name)
        self.assertIn("no-store", result["Cache-Control"])
        self.assertContains(other_browser.get(student_url(exam)), "제출한 결과 다시 보기")
        self.assertEqual(other_browser.get(result_url + "x").status_code, 404)
        submission = Submission.objects.get(exam=exam)
        staff_result = self.staff.get(reverse("submission-detail", args=[exam.pk, submission.pk]))
        self.assertContains(staff_result, "결과 링크 복사")
        self.assertContains(Client().get(staff_result.context["result_url"]), "오답 1개")

    def test_deleting_one_submission_updates_stats_and_allows_a_fresh_submission(self):
        exam = self.publish(self.create_draft(2), ["1", "2"])
        student = self.students[0]
        browser = Client()
        payload = student_payload(browser, exam, student, ["3", "3"])
        old_url = browser.post(student_url(exam), payload).context["result_url"]
        submission = exam.submissions.get(student=student)
        self.submit(exam, self.students[1], ["1", "2"])
        other = self.publish(self.create_draft(1, "다른 시험"), ["1"])
        self.submit(other, student, ["1"])
        pending_browser = Client()
        pending = student_payload(pending_browser, exam, self.students[2], ["1", "2"])

        results = reverse("exam-results", args=[exam.pk])
        delete = reverse("delete-submission", args=[exam.pk, submission.pk])
        staff_detail = reverse("submission-detail", args=[exam.pk, submission.pk])
        self.assertContains(self.staff.get(results), f'href="{delete}"')
        self.assertContains(self.staff.get(staff_detail), f'href="{delete}"')
        confirmation = self.staff.get(delete)
        self.assertContains(confirmation, student.name)
        self.assertContains(confirmation, "오답 2개")
        self.assertTrue(Submission.objects.filter(pk=submission.pk).exists())

        self.assertRedirects(self.staff.post(delete), results)
        self.assertFalse(Submission.objects.filter(pk=submission.pk).exists())
        self.assertFalse(QuestionResult.objects.filter(submission_id=submission.pk).exists())
        self.assertEqual(exam.questions.count(), 2)
        page = self.staff.get(results)
        self.assertEqual([entry.student_id for entry in page.context["entries"]], [self.students[1].pk])
        self.assertEqual((page.context["average_wrong"], page.context["median_wrong"]), (0, 0))
        history = self.staff.get(reverse("student-detail", args=[student.pk]))
        self.assertEqual(list(history.context["submissions"].values_list("exam_id", flat=True)), [other.pk])
        self.assertEqual([(unit["wrong"], unit["total"]) for unit in history.context["units"]], [(0, 1)])

        self.assertEqual(browser.get(old_url).status_code, 404)
        self.assertNotContains(browser.get(student_url(exam)), "제출한 결과 다시 보기")
        self.assertContains(browser.post(student_url(exam), payload), "삭제된 답안의 제출 양식", status_code=409)
        self.assertContains(pending_browser.post(student_url(exam), pending), "오답 0개")
        fresh_payload = student_payload(browser, exam, student, ["1", "2"])
        fresh = browser.post(student_url(exam), fresh_payload)
        self.assertContains(fresh, "오답 0개")
        self.assertContains(browser.get(fresh.context["result_url"]), "오답 0개")
        self.assertEqual(self.staff.post(delete).status_code, 404)
        self.assertEqual(exam.submissions.get(student=student).wrong_count, 0)

    def test_only_authorized_staff_can_confirm_deleting_a_closed_exam_submission(self):
        exam = self.publish(self.create_draft(1), ["1"])
        self.submit(exam, self.students[0], ["2"])
        submission = exam.submissions.get()
        self.staff.post(reverse("close-exam", args=[exam.pk]))
        delete = reverse("delete-submission", args=[exam.pk, submission.pk])
        self.assertEqual(Client().post(delete).status_code, 302)
        unprivileged = Client()
        unprivileged.force_login(get_user_model().objects.create_user("without-delete", is_staff=True))
        self.assertEqual(unprivileged.post(delete).status_code, 403)
        other = self.create_draft(1, "다른 시험")
        self.assertEqual(self.staff.post(reverse("delete-submission", args=[other.pk, submission.pk])).status_code, 404)

        secured_staff = Client(enforce_csrf_checks=True)
        secured_staff.force_login(self.assistant)
        page = secured_staff.get(delete)
        self.assertContains(page, "접수를 재개하세요")
        self.assertEqual(secured_staff.post(delete).status_code, 403)
        self.assertTrue(Submission.objects.filter(pk=submission.pk).exists())
        self.assertRedirects(secured_staff.post(delete, {
            "csrfmiddlewaretoken": secured_staff.cookies["csrftoken"].value,
        }), reverse("exam-results", args=[exam.pk]))
        self.assertFalse(exam.submissions.exists())
        exam.refresh_from_db()
        self.assertEqual(exam.status, Exam.Status.CLOSED)

    def test_session_averages_medians_and_student_history(self):
        exam = self.publish(self.create_draft(9), ["1"] * 9, [self.units[0]] * 4 + [self.units[1]] * 5)
        session_results = reverse("exam-results", args=[exam.pk])
        empty = self.staff.get(session_results)
        self.assertContains(empty, "제출 없음")
        self.assertIsNone(empty.context["average_wrong"])
        self.assertIsNone(empty.context["median_wrong"])

        for index, misses in enumerate((2, 3, 4, 9)):
            self.submit(exam, self.students[index], ["2"] * misses + ["1"] * (9 - misses))
            if index in {0, 2}:
                interim = self.staff.get(session_results)
                self.assertEqual(interim.context["median_wrong"], 2 if index == 0 else 3)
        results = self.staff.get(session_results)
        self.assertEqual([entry.wrong_count for entry in results.context["entries"]], [2, 3, 4, 9])
        self.assertEqual(results.context["average_wrong"], 4.5)
        self.assertEqual(results.context["median_wrong"], 3.5)
        self.assertContains(results, "4.5")
        self.assertContains(results, "3.5")

        next_exam = self.publish(self.create_draft(3, "중3 과학 복습"), ["1"] * 3)
        self.submit(next_exam, self.students[0], ["1", "2", "1"])
        detail = self.staff.get(reverse("student-detail", args=[self.students[0].pk]))
        self.assertContains(detail, "중3 과학 복습")
        self.assertContains(detail, "과학 단원평가")
        self.assertEqual([(s.exam.title, s.wrong_count) for s in detail.context["submissions"]],
                         [("중3 과학 복습", 1), ("과학 단원평가", 2)])
        self.assertEqual([(unit["wrong"], unit["total"]) for unit in detail.context["units"]], [(3, 7), (0, 5)])

        first_submission = Submission.objects.get(exam=exam, student=self.students[0])
        staff_review = self.staff.get(reverse("submission-detail", args=[exam.pk, first_submission.pk]))
        self.assertContains(staff_review, "제출 답")
        self.assertContains(staff_review, "오답 2개")
        self.assertEqual(len(staff_review.context["results"]), 9)


class ConcurrentSubmissionTests(TransactionTestCase):
    def test_exam_edits_and_deletion_serialize_with_student_submission(self):
        classroom, units, students = create_roster(1)
        assistant = get_user_model().objects.create_superuser("session-race", email="session-race@example.test")

        for action in ("edit", "delete"):
            with self.subTest(action=action):
                exam = Exam.objects.create(
                    classroom=classroom, title="세션 변경 동시 제출", question_count=1, status=Exam.Status.OPEN,
                )
                Question.objects.create(exam=exam, number=1, answer="1", unit=units[0])
                browser = Client()
                answers = student_payload(browser, exam, students[0], ["1"])
                staff = Client()
                staff.force_login(assistant)
                if action == "edit":
                    url = reverse("review-exam", args=[exam.pk])
                    change = {"version": 0, "action": "save", "answer_1": "2", "unit_1": units[0].pk}
                else:
                    url = reverse("delete-exam", args=[exam.pk])
                    change = {"version": 0, "submission_count": 0}
                barrier = Barrier(2, timeout=10)

                def post(attempt):
                    client, target, payload = attempt
                    try:
                        barrier.wait()
                        return client.post(target, payload).status_code
                    finally:
                        connections.close_all()

                with ThreadPoolExecutor(max_workers=2) as workers:
                    staff_status, student_status = list(workers.map(post, [
                        (staff, url, change), (browser, student_url(exam), answers),
                    ]))

                if action == "edit":
                    self.assertEqual(staff_status, 302)
                    self.assertIn(student_status, (200, 409))
                    self.assertEqual(Question.objects.get(exam=exam).answer, "2")
                    for submission in exam.submissions.all():
                        self.assertEqual(submission.wrong_count, 1)
                        self.assertFalse(submission.results.get().is_correct)
                elif staff_status == 302:
                    self.assertEqual(student_status, 404)
                    self.assertFalse(Exam.objects.filter(pk=exam.pk).exists())
                    self.assertFalse(Submission.objects.filter(exam_id=exam.pk).exists())
                else:
                    self.assertEqual((staff_status, student_status), (409, 200))
                    self.assertEqual(exam.submissions.count(), 1)

    def test_one_class_can_submit_at_once_and_duplicates_stay_single(self):
        classroom, units, students = create_roster(24)
        exam = Exam.objects.create(
            classroom=classroom, title="동시 제출 확인", question_count=30, status=Exam.Status.OPEN
        )
        Question.objects.bulk_create([
            Question(exam=exam, number=number, answer="1", unit=units[0])
            for number in range(1, 31)
        ])
        clients_and_answers = [
            (browser, student_payload(browser, exam, student, ["1"] * 30))
            for browser, student in [(Client(), student) for student in [*students, students[0]]]
        ]
        barrier = Barrier(len(clients_and_answers), timeout=10)

        def submit(pair):
            browser, payload = pair
            try:
                barrier.wait()
                return browser.post(student_url(exam), payload).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(clients_and_answers)) as worker:
            statuses = list(worker.map(submit, clients_and_answers))
        self.assertEqual(statuses.count(200), len(students), statuses)
        self.assertEqual(statuses.count(409), 1, statuses)
        self.assertEqual(Submission.objects.filter(exam=exam, wrong_count=0).count(), len(students))
        self.assertEqual(sum(submission.results.count() for submission in exam.submissions.all()), 720)


    def test_close_and_student_submissions_agree_on_cutoff(self):
        classroom, units, students = create_roster(12)
        exam = Exam.objects.create(
            classroom=classroom, title="마감 확인", question_count=1, status=Exam.Status.OPEN
        )
        Question.objects.create(exam=exam, number=1, answer="1", unit=units[0])
        assistant = get_user_model().objects.create_superuser("close-test", email="close-test@example.test")
        staff = Client()
        staff.force_login(assistant)

        attempts = [(staff, reverse("close-exam", args=[exam.pk]), {})]
        for student in students:
            browser = Client()
            attempts.append((browser, student_url(exam), student_payload(browser, exam, student, ["1"])))
        barrier = Barrier(len(attempts), timeout=10)

        def post(attempt):
            browser, url, data = attempt
            try:
                barrier.wait()
                return browser.post(url, data).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(attempts)) as workers:
            close_status, *student_statuses = workers.map(post, attempts)
        self.assertEqual(close_status, 302)
        self.assertTrue(set(student_statuses) <= {200, 409}, student_statuses)

        exam.refresh_from_db()
        submissions = list(exam.submissions.all())
        self.assertEqual(exam.status, Exam.Status.CLOSED)
        self.assertEqual(len(submissions), student_statuses.count(200))
        for submission in submissions:
            self.assertLessEqual(submission.submitted_at, exam.closed_at)
            self.assertEqual(submission.results.count(), 1)


def provider_result(rows):
    return json.dumps({
        "choices": [{
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": json.dumps({"rows": rows})},
        }]
    }).encode()


class ClassroomDailyAttitudeNoticeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_assistants", verbosity=0)
        cls.classroom, cls.units, cls.students = create_roster(3)
        cls.grade2 = Grade.objects.create(name="중2")
        cls.classroom2 = Classroom.objects.create(grade=cls.grade2, name="일요반")
        cls.assistant = get_user_model().objects.create_user(
            "assistant_new", password="Integration-test-pass123!", is_staff=True
        )
        cls.assistant.groups.add(Group.objects.get(name="조교"))

    def setUp(self):
        self.staff = Client()
        self.assertTrue(self.staff.login(username="assistant_new", password="Integration-test-pass123!"))

    def test_classroom_cards_and_classroom_management(self):
        list_url = reverse("classroom-list")
        page = self.staff.get(list_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'class="classroom-grid"')
        self.assertContains(page, self.classroom.name)
        self.assertContains(page, self.classroom2.name)

        filtered = self.staff.get(list_url, {"grade": self.grade2.pk})
        self.assertContains(filtered, self.classroom2.name)
        self.assertNotContains(filtered, self.classroom.name)

        created = self.staff.post(list_url, {"grade": self.grade2.pk, "name": "심화반"})
        new_cls = Classroom.objects.get(grade=self.grade2, name="심화반")
        self.assertRedirects(created, reverse("classroom-detail", args=[new_cls.pk]))

        detail_url = reverse("classroom-detail", args=[new_cls.pk])
        add_url = reverse("classroom-add-student", args=[new_cls.pk])
        added = self.staff.post(add_url, {"name": "김과학", "school": "한빛중", "submission_name": ""})
        self.assertRedirects(added, detail_url)
        enrollment = Enrollment.objects.get(classroom=new_cls, student__name="김과학")
        self.assertTrue(enrollment.active)
        self.assertContains(self.staff.get(detail_url), "김과학")

        toggle_url = reverse("toggle-enrollment-active", args=[new_cls.pk, enrollment.pk])
        self.assertRedirects(self.staff.post(toggle_url), detail_url)
        enrollment.refresh_from_db()
        self.assertFalse(enrollment.active)

        new_exam_page = self.staff.get(reverse("new-exam"), {"classroom": new_cls.pk})
        self.assertEqual(new_exam_page.context["form"].initial.get("classroom"), new_cls.pk)

    def test_daily_check_attendance_homework_and_cumulative_clinic_photos(self):
        daily_url = reverse("classroom-daily-check", args=[self.classroom.pk])
        s1, s2, s3 = self.students
        day1 = "2026-12-10"
        day2 = "2026-12-12"

        png1 = SimpleUploadedFile("clinic1.png", b"\x89PNG\r\n\x1a\nphoto-one", "image/png")
        jpg2 = SimpleUploadedFile("clinic2.jpg", b"\xff\xd8\xff\xe0photo-two", "image/jpeg")

        resp1 = self.staff.post(daily_url, {
            "date": day1,
            f"attendance_{s1.pk}": DailyCheck.Attendance.LATE,
            f"late_minutes_{s1.pk}": "15",
            f"homework_{s1.pk}": DailyCheck.Homework.PARTIAL,
            f"note_{s1.pk}": "오답 정리 보완",
            f"photo_caption_{s1.pk}": "1차 클리닉",
            f"photos_{s1.pk}": png1,
            f"attendance_{s2.pk}": DailyCheck.Attendance.PRESENT,
            f"homework_{s2.pk}": DailyCheck.Homework.DONE,
            f"attendance_{s3.pk}": DailyCheck.Attendance.ABSENT,
            f"homework_{s3.pk}": DailyCheck.Homework.MISSING,
        })
        self.assertRedirects(resp1, f"{daily_url}?date={day1}")

        check1 = DailyCheck.objects.get(classroom=self.classroom, student=s1, date=day1)
        self.assertEqual(check1.attendance, DailyCheck.Attendance.LATE)
        self.assertEqual(check1.late_minutes, 15)
        self.assertEqual(check1.homework, DailyCheck.Homework.PARTIAL)
        self.assertEqual(ClinicPhoto.objects.filter(student=s1).count(), 1)

        # Second day adds another clinic photo cumulatively without replacing day 1
        resp2 = self.staff.post(daily_url, {
            "date": day2,
            f"attendance_{s1.pk}": DailyCheck.Attendance.PRESENT,
            f"homework_{s1.pk}": DailyCheck.Homework.DONE,
            f"photo_caption_{s1.pk}": "2차 클리닉",
            f"photos_{s1.pk}": jpg2,
            f"attendance_{s2.pk}": DailyCheck.Attendance.PRESENT,
            f"homework_{s2.pk}": DailyCheck.Homework.DONE,
            f"attendance_{s3.pk}": DailyCheck.Attendance.PRESENT,
            f"homework_{s3.pk}": DailyCheck.Homework.DONE,
        })
        self.assertRedirects(resp2, f"{daily_url}?date={day2}")
        self.assertEqual(ClinicPhoto.objects.filter(student=s1).count(), 2)

        # Visible in student roster and student detail
        roster_page = self.staff.get(reverse("student-list"))
        self.assertContains(roster_page, "2장")
        detail_page = self.staff.get(reverse("student-detail", args=[s1.pk]))
        self.assertContains(detail_page, "누적 2장")
        self.assertContains(detail_page, "1차 클리닉")
        self.assertContains(detail_page, "2차 클리닉")

        photo = ClinicPhoto.objects.filter(student=s1).first()
        img_url = reverse("clinic-photo-image", args=[photo.pk])
        # Anonymous user cannot view clinic photos
        self.assertEqual(Client().get(img_url).status_code, 302)
        img_resp = self.staff.get(img_url)
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp["X-Content-Type-Options"], "nosniff")

        # Delete one clinic photo
        del_url = reverse("delete-clinic-photo", args=[photo.pk])
        self.staff.post(del_url)
        self.assertEqual(ClinicPhoto.objects.filter(student=s1).count(), 1)

    def test_student_attitude_and_parent_notice_composer(self):
        student = self.students[0]
        attitude_url = reverse("student-attitude-update", args=[student.pk])
        attitude_text = "수업 집중도가 매우 높고 질문을 적극적으로 합니다."
        resp = self.staff.post(attitude_url, {"study_attitude": attitude_text})
        self.assertRedirects(resp, reverse("student-detail", args=[student.pk]))
        student.refresh_from_db()
        self.assertEqual(student.study_attitude, attitude_text)
        self.assertIsNotNone(student.study_attitude_updated_at)

        today = timezone.localdate()
        DailyCheck.objects.create(
            classroom=self.classroom,
            student=student,
            date=today,
            attendance=DailyCheck.Attendance.LATE,
            late_minutes=10,
            homework=DailyCheck.Homework.DONE,
            note="실험 정리 우수",
        )
        ClinicPhoto.objects.create(
            student=student,
            classroom=self.classroom,
            date=today,
            caption="오답 클리닉 완료",
            filename="c.png",
            content_type="image/png",
            image_data=b"\x89PNG\r\n\x1a\nfixture",
        )

        notice_url = reverse("notice-composer")
        page = self.staff.get(notice_url, {
            "classroom": self.classroom.pk,
            "student": student.pk,
            "start": today.isoformat(),
            "end": today.isoformat(),
        })
        self.assertEqual(page.status_code, 200)
        self.assertTrue(NoticeTemplate.objects.filter(is_default=True).exists())
        draft = page.context["draft_content"]
        self.assertIn(student.name, draft)
        self.assertIn("지각 1회", draft)
        self.assertIn("10분", draft)
        self.assertIn("완료 1회", draft)
        self.assertIn("오답 클리닉 완료", draft)
        self.assertIn(attitude_text, draft)

        # Save personalized notice
        saved_resp = self.staff.post(notice_url, {
            "action": "save_notice",
            "classroom": self.classroom.pk,
            "student": student.pk,
            "template": page.context["selected_template"].pk,
            "start": today.isoformat(),
            "end": today.isoformat(),
            "title": "주간 학습 안내문",
            "content": draft,
        })
        self.assertEqual(saved_resp.status_code, 302)
        self.assertEqual(ParentNotice.objects.filter(student=student).count(), 1)

        # Save custom template
        tpl_resp = self.staff.post(reverse("notice-template-save"), {
            "name": "간단 안내문",
            "body": "{학생명} 학생 안내: {학습태도} / {출결요약}",
            "is_default": "",
            "classroom": self.classroom.pk,
            "student": student.pk,
        })
        self.assertEqual(tpl_resp.status_code, 302)
        custom_tpl = NoticeTemplate.objects.get(name="간단 안내문")
        custom_page = self.staff.get(notice_url, {
            "classroom": self.classroom.pk,
            "student": student.pk,
            "template": custom_tpl.pk,
            "start": today.isoformat(),
            "end": today.isoformat(),
        })
        self.assertIn(attitude_text, custom_page.context["draft_content"])

        # Liner AI polish endpoint
        with override_settings(LINER_API_KEY="fixture-liner-key"):
            with patch("grading.extraction.urlopen") as transport:
                transport.return_value.__enter__.return_value.read.return_value = json.dumps({
                    "choices": [{"finish_reason": "stop", "message": {"content": "다듬어진 안내문입니다."}}]
                }).encode()
                polish_resp = self.staff.post(reverse("notice-polish"), {
                    "content": draft,
                    "student_name": student.name,
                })
        self.assertEqual(polish_resp.status_code, 200)
        self.assertEqual(polish_resp.json()["content"], "다듬어진 안내문입니다.")
