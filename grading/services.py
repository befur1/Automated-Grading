import uuid

from django.core import signing
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .forms import NEW_UNIT
from .models import (
    ClinicPhoto, Enrollment, Exam, Question, QuestionResult, RevokedSubmissionToken, Submission, Unit, normalize_name,
    normalize_unit,
)

MAX_CLINIC_PHOTO_BYTES = 5 * 1024 * 1024


class ClinicPhotoError(Exception):
    pass


def detect_clinic_image_type(contents):
    if contents.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if contents.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(contents) >= 12 and contents[:4] == b"RIFF" and contents[8:12] == b"WEBP":
        return "image/webp"
    return None


def save_clinic_photo(upload, *, student, classroom, check_date, caption=""):
    if upload.size > MAX_CLINIC_PHOTO_BYTES:
        raise ClinicPhotoError("클리닉 사진은 한 장당 5MB 이하로 올려 주세요.")
    contents = upload.read(MAX_CLINIC_PHOTO_BYTES + 1)
    if len(contents) > MAX_CLINIC_PHOTO_BYTES:
        raise ClinicPhotoError("클리닉 사진은 한 장당 5MB 이하로 올려 주세요.")
    content_type = detect_clinic_image_type(contents)
    if not content_type:
        raise ClinicPhotoError("클리닉 사진은 PNG, JPG, WebP 이미지만 올릴 수 있습니다.")
    filename = (getattr(upload, "name", "") or "")[:150]
    return ClinicPhoto.objects.create(
        student=student,
        classroom=classroom,
        date=check_date,
        caption=caption.strip()[:150],
        filename=filename,
        content_type=content_type,
        image_data=contents,
    )

TOKEN_SALT = "grading.submission"
TOKEN_AGE_SECONDS = 24 * 3600
RESULT_SALT = "grading.result"


class ReviewConflict(Exception):
    pass


class SubmissionError(Exception):
    pass


@transaction.atomic
def save_review(exam_id, form, *, publish):
    exam = Exam.objects.select_related("classroom").select_for_update(of=("self",)).get(pk=exam_id)
    data = form.cleaned_data
    if exam.review_version != data["version"]:
        raise ReviewConflict
    has_submissions = exam.submissions.exists()
    count = data["question_count"] or exam.question_count
    if (count != exam.question_count or form.data.get("action") == "resize") and has_submissions:
        raise ReviewConflict
    if publish and exam.status != Exam.Status.DRAFT:
        raise ReviewConflict
    selected = {number: data[f"unit_{number}"] for number in form.numbers}
    unit_ids = {int(value) for value in selected.values() if value and value != NEW_UNIT}
    current_unit_ids = set(
        exam.classroom.grade.unit_set.filter(pk__in=unit_ids).values_list("pk", flat=True)
    )
    if unit_ids != current_unit_ids:
        raise ReviewConflict

    new_names = {}
    for number, value in selected.items():
        if value == NEW_UNIT:
            name = data[f"new_unit_{number}"]
            new_names.setdefault(normalize_unit(name), name)
    registered_ids = {}
    for normalized_name, name in sorted(new_names.items()):
        unit, _ = Unit.objects.get_or_create(
            grade_id=exam.classroom.grade_id, normalized_name=normalized_name, defaults={"name": name},
        )
        registered_ids[normalized_name] = unit.pk

    questions = {
        question.number: question for question in exam.questions.filter(number__lte=count)
    }
    for number, unit_id in selected.items():
        question = questions[number]
        question.answer = data[f"answer_{number}"]
        if unit_id == NEW_UNIT:
            unit_id = registered_ids[normalize_unit(data[f"new_unit_{number}"])]
        question.unit_id = int(unit_id) if unit_id else None
    Question.objects.bulk_update(questions.values(), ["answer", "unit"])
    if has_submissions:
        results = list(QuestionResult.objects.filter(submission__exam=exam).select_related("question"))
        for result in results:
            result.is_correct = result.response == result.question.answer
        QuestionResult.objects.bulk_update(results, ["is_correct"])
        submissions = list(exam.submissions.annotate(
            updated_wrong=Count("results", filter=Q(results__is_correct=False)),
        ))
        for submission in submissions:
            submission.wrong_count = submission.updated_wrong
        Submission.objects.bulk_update(submissions, ["wrong_count"])

    if count < exam.question_count:
        exam.questions.filter(number__gt=count).delete()
    elif count > exam.question_count:
        Question.objects.bulk_create([
            Question(exam=exam, number=number)
            for number in range(exam.question_count + 1, count + 1)
        ])
    exam.question_count = count
    exam.title = data["title"]
    exam.review_version += 1
    fields = ["question_count", "title", "review_version"]
    if form.data.get("action") == "resize" and exam.status != Exam.Status.DRAFT:
        exam.status = Exam.Status.DRAFT
        exam.closed_at = None
        fields += ["status", "closed_at"]
    if publish:
        exam.status = Exam.Status.OPEN
        exam.opened_at = timezone.now()
        fields += ["status", "opened_at"]
    exam.save(update_fields=fields)
    return count


def make_submission_token(exam):
    return signing.dumps({
        "exam": str(exam.public_id), "request": str(uuid.uuid4()), "version": exam.review_version,
    }, salt=TOKEN_SALT)


def read_submission_token(exam, token):
    try:
        data = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_AGE_SECONDS)
        if data["exam"] == str(exam.public_id):
            request_id = uuid.UUID(data["request"])
            if data.get("version", exam.review_version) != exam.review_version and not (
                Submission.objects.filter(exam=exam, request_id=request_id).exists()
            ):
                raise SubmissionError("시험 내용이 변경되었습니다. 새로고침 후 답안을 확인해 주세요.")
            return request_id
    except (signing.BadSignature, ValueError, TypeError, KeyError):
        pass
    raise SubmissionError("제출 화면이 만료되었습니다. 페이지를 새로 고친 뒤 다시 제출해 주세요.")


@transaction.atomic
def submit_answers(exam_id, request_id, student_name, answers, *, expected_version=None):
    exam = Exam.objects.select_for_update().get(pk=exam_id)
    existing = Submission.objects.filter(exam=exam, request_id=request_id).first()
    if existing:
        # A signed form token allows a browser to repeat the same submission after a lost response.
        old_answers = list(existing.results.values_list("response", flat=True))
        if answers == old_answers and normalize_name(existing.submitted_name) == normalize_name(student_name):
            return existing
        raise SubmissionError("이 양식은 이미 제출되었습니다. 새 제출 화면을 열어 주세요.")

    if exam.status != Exam.Status.OPEN:
        raise SubmissionError("답안 접수가 마감되었습니다.")
    if expected_version is not None and exam.review_version != expected_version:
        raise SubmissionError("시험 내용이 변경되었습니다. 새로고침 후 답안을 확인해 주세요.")
    if RevokedSubmissionToken.objects.filter(pk=request_id).exists():
        raise SubmissionError("삭제된 답안의 제출 양식입니다. 시험 링크를 새로 열고 다시 제출해 주세요.")

    enrollment = Enrollment.objects.filter(
        classroom_id=exam.classroom_id, normalized_name=normalize_name(student_name), active=True
    ).first()
    if enrollment is None:
        raise SubmissionError("반 명단과 이름이 일치하지 않습니다. 조교에게 제출 이름을 확인해 주세요.")
    if Submission.objects.filter(exam=exam, student_id=enrollment.student_id).exists():
        raise SubmissionError("이미 제출된 답안이 있습니다. 조교에게 확인해 주세요.")

    questions = list(exam.questions.all())
    if len(questions) != len(answers) or any(not question.answer for question in questions):
        raise SubmissionError("시험 문항을 확인할 수 없습니다. 조교에게 알려 주세요.")
    results = [
        QuestionResult(question=question, response=answer, is_correct=question.answer == answer)
        for question, answer in zip(questions, answers, strict=True)
    ]
    submission = Submission.objects.create(
        exam=exam, student_id=enrollment.student_id, request_id=request_id,
        submitted_name=enrollment.submission_name,
        wrong_count=sum(not result.is_correct for result in results),
    )
    for result in results:
        result.submission = submission
    QuestionResult.objects.bulk_create(results)
    return submission


def make_result_token(submission):
    return signing.dumps(
        {"submission": submission.pk, "request": str(submission.request_id)}, salt=RESULT_SALT,
    )
