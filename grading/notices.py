import re
from collections import Counter

from django.db.models import Count, Q

from .models import ClinicPhoto, DailyCheck, NoticeTemplate, QuestionResult, Submission

DEFAULT_TEMPLATE_NAME = "기본 학습 안내문"
DEFAULT_TEMPLATE_BODY = (
    "안녕하세요, {학생명} 학생 학부모님.\n"
    "{반명} 학습 현황 안내드립니다. ({기간})\n\n"
    "■ 출결 현황\n"
    "{출결요약}\n\n"
    "■ 숙제 수행 현황\n"
    "{숙제요약}\n\n"
    "■ 클리닉 진행 현황\n"
    "{클리닉요약}\n\n"
    "■ 평소 학습태도\n"
    "{학습태도}\n\n"
    "■ 최근 시험 현황\n"
    "{시험요약}\n\n"
    "가정에서도 많은 격려 부탁드리며, 궁금하신 점은 언제든 편하게 연락 주세요.\n"
    "감사합니다."
)

TEMPLATE_PLACEHOLDERS = [
    ("{학생명}", "학생 이름"),
    ("{학교}", "학생 학교"),
    ("{반명}", "소속 반 이름"),
    ("{기간}", "조회 기간"),
    ("{출결요약}", "기간 내 출석·지각·결석 요약"),
    ("{숙제요약}", "기간 내 숙제 수행 요약"),
    ("{클리닉요약}", "기간 내 및 누적 클리닉 사진 요약"),
    ("{학습태도}", "저장된 평소 학습태도"),
    ("{시험요약}", "기간 내 시험 결과 및 취약 단원"),
]

_PLACEHOLDER_PATTERN = re.compile(
    r"\{(" + "|".join(re.escape(token[1:-1]) for token, _ in TEMPLATE_PLACEHOLDERS) + r")\}"
)


def get_or_create_default_template():
    template = NoticeTemplate.objects.filter(is_default=True).first()
    if template:
        return template
    template, _ = NoticeTemplate.objects.get_or_create(
        name=DEFAULT_TEMPLATE_NAME,
        defaults={"body": DEFAULT_TEMPLATE_BODY, "is_default": True},
    )
    if not template.is_default:
        template.is_default = True
        template.save(update_fields=["is_default"])
    return template


def format_period(period_start, period_end):
    if period_start == period_end:
        return period_start.strftime("%Y.%m.%d")
    return f"{period_start.strftime('%Y.%m.%d')} ~ {period_end.strftime('%Y.%m.%d')}"


def build_student_notice_context(student, classroom, period_start, period_end):
    checks_qs = DailyCheck.objects.filter(
        student=student, date__range=(period_start, period_end)
    ).select_related("classroom__grade").order_by("date", "pk")
    if classroom is not None:
        checks_qs = checks_qs.filter(classroom=classroom)
    checks = list(checks_qs)

    attendance_counts = Counter(check.attendance for check in checks)
    homework_counts = Counter(check.homework for check in checks)

    if checks:
        parts = []
        for code, label in DailyCheck.Attendance.choices:
            count = attendance_counts.get(code, 0)
            if count:
                parts.append(f"{label} {count}회")
        attendance_lines = [f"총 {len(checks)}회 수업 기준: {', '.join(parts)}"]
        details = []
        for check in checks:
            if check.attendance == DailyCheck.Attendance.LATE:
                mins = f" ({check.late_minutes}분)" if check.late_minutes else ""
                details.append(f"{check.date.strftime('%m/%d')} 지각{mins}")
            elif check.attendance in {DailyCheck.Attendance.ABSENT, DailyCheck.Attendance.EXCUSED}:
                details.append(f"{check.date.strftime('%m/%d')} {check.get_attendance_display()}")
            if check.note:
                details.append(f"{check.date.strftime('%m/%d')} 메모: {check.note}")
        if details:
            attendance_lines.append("세부 기록: " + ", ".join(details))
        attendance_summary = "\n".join(attendance_lines)

        hw_parts = []
        for code, label in DailyCheck.Homework.choices:
            count = homework_counts.get(code, 0)
            if count:
                hw_parts.append(f"{label} {count}회")
        homework_lines = [", ".join(hw_parts)]
        hw_issues = [
            f"{check.date.strftime('%m/%d')} {check.get_homework_display()}"
            for check in checks
            if check.homework in {DailyCheck.Homework.PARTIAL, DailyCheck.Homework.MISSING}
        ]
        if hw_issues:
            homework_lines.append("보완 필요: " + ", ".join(hw_issues))
        homework_summary = "\n".join(homework_lines)
    else:
        attendance_summary = "해당 기간에 기록된 출결 내역이 없습니다."
        homework_summary = "해당 기간에 기록된 숙제 내역이 없습니다."

    period_photos_qs = ClinicPhoto.objects.filter(
        student=student, date__range=(period_start, period_end)
    ).order_by("-date", "-uploaded_at")
    if classroom is not None:
        period_photos_qs = period_photos_qs.filter(classroom=classroom)
    period_photos = list(period_photos_qs)
    total_clinic_photos = ClinicPhoto.objects.filter(student=student).count()

    if period_photos:
        dates = ", ".join(
            f"{photo.date.strftime('%m/%d')}" + (f"({photo.caption})" if photo.caption else "")
            for photo in period_photos[:5]
        )
        clinic_summary = (
            f"기간 내 클리닉 기록 {len(period_photos)}건 (누적 {total_clinic_photos}건)\n"
            f"기록 일자: {dates}"
        )
    elif total_clinic_photos:
        clinic_summary = f"해당 기간 클리닉 사진은 없으며, 누적 클리닉 사진은 총 {total_clinic_photos}건입니다."
    else:
        clinic_summary = "등록된 클리닉 사진 기록이 없습니다."

    attitude_text = student.study_attitude.strip() or "아직 등록된 평소 학습태도 메모가 없습니다."

    submissions_qs = Submission.objects.filter(
        student=student, submitted_at__date__range=(period_start, period_end)
    ).select_related("exam", "exam__classroom__grade").order_by("-submitted_at")
    if classroom is not None:
        submissions_qs = submissions_qs.filter(exam__classroom=classroom)
    submissions = list(submissions_qs)
    if submissions:
        exam_lines = [
            f"- {sub.exam.title} ({sub.submitted_at.strftime('%m/%d')}): 오답 {sub.wrong_count}/{sub.exam.question_count}문항"
            for sub in submissions[:5]
        ]
        weak_units = list(
            QuestionResult.objects.filter(submission__in=submissions, is_correct=False)
            .exclude(question__unit__isnull=True)
            .values("question__unit__name")
            .annotate(wrong=Count("pk"))
            .order_by("-wrong", "question__unit__name")[:3]
        )
        if weak_units:
            unit_text = ", ".join(f"{u['question__unit__name']}({u['wrong']}문항)" for u in weak_units)
            exam_lines.append(f"주요 보완 단원: {unit_text}")
        exam_summary = "\n".join(exam_lines)
    else:
        exam_summary = "해당 기간에 응시한 시험 기록이 없습니다."

    classroom_name = str(classroom) if classroom else "전체 반"
    values = {
        "학생명": student.name,
        "학교": student.school or "미입력",
        "반명": classroom_name,
        "기간": format_period(period_start, period_end),
        "출결요약": attendance_summary,
        "숙제요약": homework_summary,
        "클리닉요약": clinic_summary,
        "학습태도": attitude_text,
        "시험요약": exam_summary,
    }
    summary = {
        "checks": checks,
        "attendance_counts": {
            "present": attendance_counts.get(DailyCheck.Attendance.PRESENT, 0),
            "late": attendance_counts.get(DailyCheck.Attendance.LATE, 0),
            "absent": attendance_counts.get(DailyCheck.Attendance.ABSENT, 0),
            "excused": attendance_counts.get(DailyCheck.Attendance.EXCUSED, 0),
        },
        "homework_counts": {
            "done": homework_counts.get(DailyCheck.Homework.DONE, 0),
            "partial": homework_counts.get(DailyCheck.Homework.PARTIAL, 0),
            "missing": homework_counts.get(DailyCheck.Homework.MISSING, 0),
            "unchecked": homework_counts.get(DailyCheck.Homework.UNCHECKED, 0),
        },
        "period_photos": period_photos,
        "total_clinic_photos": total_clinic_photos,
        "study_attitude": student.study_attitude.strip(),
        "submissions": submissions,
    }
    return values, summary


def render_notice_template(template_body, values):
    def replace(match):
        return str(values.get(match.group(1), match.group(0)))

    return _PLACEHOLDER_PATTERN.sub(replace, template_body)
