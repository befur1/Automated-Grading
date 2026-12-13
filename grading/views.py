from datetime import date, timedelta
from functools import wraps
from statistics import mean, median
from urllib.parse import urlencode
from uuid import UUID

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Count, Prefetch, Q
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .extraction import (
    ExtractionError,
    PROMPTS,
    extract_rows,
    parse_pasted_table,
    polish_notice_with_liner,
    prepare_review,
)
from .forms import (
    ClassroomCreateForm,
    ClassroomStudentAddForm,
    ExamForm,
    NoticeTemplateForm,
    ReviewForm,
    SessionActionForm,
    StudentAttitudeForm,
    SubmissionForm,
)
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
    RevokedSubmissionToken,
    Student,
    Submission,
    normalize_name,
)
from .notices import (
    TEMPLATE_PLACEHOLDERS,
    build_student_notice_context,
    get_or_create_default_template,
    render_notice_template,
)
from .services import (
    ClinicPhotoError,
    ReviewConflict,
    SubmissionError,
    RESULT_SALT,
    make_result_token,
    make_submission_token,
    read_submission_token,
    save_clinic_photo,
    save_review,
    submit_answers,
)


def staff_only(view):
    @login_required
    @never_cache
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_staff or not request.user.has_perm("grading.operate_exams"):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


@require_GET
def healthcheck(request):
    return HttpResponse("ok", content_type="text/plain")


@staff_only
@require_GET
def dashboard(request):
    all_exams = list(Exam.objects.select_related("classroom__grade").annotate(
        participant_count=Count("submissions")
    ).order_by("-created_at", "-pk"))
    selected_status = request.GET.get("status")
    if selected_status not in Exam.Status.values:
        selected_status = ""
    selected_sort = "oldest" if request.GET.get("sort") == "oldest" else "newest"
    exams = [exam for exam in all_exams if not selected_status or exam.status == selected_status]
    if selected_sort == "oldest":
        exams.reverse()
    open_exams = [exam for exam in all_exams if exam.status == Exam.Status.OPEN]
    drafts = [exam for exam in all_exams if exam.status == Exam.Status.DRAFT]

    end = timezone.localdate()
    start = end - timedelta(days=6)
    counts = dict(
        Submission.objects.filter(submitted_at__date__range=(start, end))
        .annotate(day=TruncDate("submitted_at")).values("day")
        .annotate(total=Count("pk")).values_list("day", "total")
    )
    peak = max(counts.values(), default=1)
    activity = []
    for offset in range(7):
        day = start + timedelta(days=offset)
        count = counts.get(day, 0)
        activity.append({"day": day, "total": count, "height": 100 * count // peak})

    return render(request, "grading/dashboard.html", {
        "exams": exams,
        "exam_count": len(all_exams),
        "open_count": len(open_exams),
        "draft_count": len(drafts),
        "submission_count": sum(exam.participant_count for exam in all_exams),
        "open_exams": open_exams[:4],
        "drafts": drafts[:4],
        "status_choices": [("", "전체"), *Exam.Status.choices],
        "selected_status": selected_status,
        "selected_sort": selected_sort,
        "next_sort": "newest" if selected_sort == "oldest" else "oldest",
        "activity": activity,
        "activity_count": sum(counts.values()),
        "today": end,
    })


@staff_only
@require_http_methods(["GET", "POST"])
def new_exam(request):
    if request.method == "POST":
        form = ExamForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                exam = form.save()
                Question.objects.bulk_create([
                    Question(exam=exam, number=number)
                    for number in range(1, exam.question_count + 1)
                ])
            return redirect("review-exam", pk=exam.pk)
    else:
        initial = {}
        classroom_id = request.GET.get("classroom")
        if classroom_id and classroom_id.isdigit():
            if Classroom.objects.filter(pk=int(classroom_id)).exists():
                initial["classroom"] = int(classroom_id)
        form = ExamForm(initial=initial)
    return render(request, "grading/new_exam.html", {"form": form})


@staff_only
@require_http_methods(["GET", "POST"])
def review_exam(request, pk):
    exam = get_object_or_404(Exam.objects.select_related("classroom__grade"), pk=pk)
    status = 200
    if request.method == "POST":
        form = ReviewForm(exam, request.POST)
        action = request.POST.get("action")
        if action not in {"save", "publish", "resize"} or (
            action == "publish" and exam.status != Exam.Status.DRAFT
        ):
            form.is_valid()
            form.add_error(None, "저장할 작업을 다시 선택해 주세요.")
        if form.is_valid():
            try:
                count = save_review(exam.pk, form, publish=action == "publish")
            except (ReviewConflict, Exam.DoesNotExist):
                status = 409
                form.add_error(
                    None,
                    "다른 화면에서 시험을 수정했습니다. 입력을 확인한 뒤 새 검수 화면을 열어 주세요.",
                )
            else:
                if action == "publish":
                    messages.success(request, "학생 답안 접수를 시작했습니다.")
                    return redirect("exam-results", pk=pk)
                if action == "resize":
                    messages.success(request, f"문항 수 {count}개와 검수 내용을 저장했습니다.")
                else:
                    messages.success(request, "시험 변경 사항을 저장하고 채점 결과를 반영했습니다.")
                return redirect("review-exam", pk=pk)
    else:
        form = ReviewForm(exam)

    return render(request, "grading/review.html", {"exam": exam, "form": form}, status=status)


@staff_only
@require_POST
def extract_document(request, pk, kind):
    if kind not in PROMPTS:
        raise Http404
    exam = get_object_or_404(Exam.objects.select_related("classroom__grade"), pk=pk)
    try:
        document = request.FILES.get("document")
        table_text = request.POST.get("table_text", "")
        if document or not table_text.strip():
            rows = extract_rows(document, kind, exam.question_count)
        else:
            rows = parse_pasted_table(table_text, kind)
    except ExtractionError as error:
        return JsonResponse({"error": str(error)}, status=422)
    units = exam.classroom.grade.unit_set.all() if kind == "units" else []
    review, warnings = prepare_review(rows, kind, exam.question_count, units)
    return JsonResponse({"rows": review, "warnings": warnings})


@staff_only
@require_GET
def exam_results(request, pk):
    exam = get_object_or_404(Exam.objects.select_related("classroom__grade"), pk=pk)
    if exam.status == Exam.Status.DRAFT:
        return redirect("review-exam", pk=pk)
    entries = list(exam.submissions.order_by("submitted_name", "pk"))
    counts = [entry.wrong_count for entry in entries]
    student_url = request.build_absolute_uri(reverse("student-exam", args=[exam.public_id]))
    return render(request, "grading/exam_results.html", {
        "exam": exam,
        "entries": entries,
        "average_wrong": mean(counts) if counts else None,
        "median_wrong": median(counts) if counts else None,
        "student_url": student_url,
        "version": exam.review_version,
    })


@staff_only
@require_POST
def close_exam(request, pk):
    with transaction.atomic():
        exam = get_object_or_404(Exam.objects.select_for_update(), pk=pk)
        if exam.status == Exam.Status.OPEN:
            exam.status = Exam.Status.CLOSED
            exam.closed_at = timezone.now()
            exam.save(update_fields=["status", "closed_at"])
            messages.success(request, "답안 접수를 마감했습니다.")
    return redirect("exam-results", pk=exam.pk)


@staff_only
@require_POST
def reopen_exam(request, pk):
    form = SessionActionForm(request.POST)
    with transaction.atomic():
        exam = get_object_or_404(Exam.objects.select_for_update(), pk=pk)
        if (
            not form.is_valid() or form.cleaned_data["version"] != exam.review_version
            or exam.status != Exam.Status.CLOSED
        ):
            return render(request, "grading/session_error.html", {
                "exam": exam, "error": "마감된 세션만 재개할 수 있습니다. 시험 상태를 다시 확인해 주세요.",
            }, status=409)
        exam.status = Exam.Status.OPEN
        exam.closed_at = None
        exam.review_version += 1
        exam.save(update_fields=["status", "closed_at", "review_version"])
    messages.success(request, "답안 접수를 다시 시작했습니다.")
    return redirect("exam-results", pk=pk)


@staff_only
@require_http_methods(["GET", "POST"])
def delete_exam(request, pk):
    if request.method == "POST":
        form = SessionActionForm(request.POST)
        with transaction.atomic():
            exam = get_object_or_404(Exam.objects.select_for_update(), pk=pk)
            count = exam.submissions.count()
            if (
                not form.is_valid() or form.cleaned_data["version"] != exam.review_version
                or form.cleaned_data["submission_count"] != count
            ):
                return render(request, "grading/session_error.html", {
                    "exam": exam, "error": "시험 또는 제출 인원이 변경되었습니다. 삭제 화면을 다시 열어 확인해 주세요.",
                }, status=409)
            QuestionResult.objects.filter(submission__exam=exam).delete()
            exam.submissions.all().delete()
            exam.questions.all().delete()
            exam.delete()
        messages.success(request, "시험 세션과 제출된 답안을 삭제했습니다.")
        return redirect("dashboard")
    exam = get_object_or_404(Exam, pk=pk)
    count = exam.submissions.count()
    return render(request, "grading/delete_exam.html", {
        "exam": exam, "submission_count": count,
        "form": SessionActionForm(initial={"version": exam.review_version, "submission_count": count}),
    })


@staff_only
@require_GET
def student_list(request):
    query = request.GET.get("q", "").strip()[:60]
    classroom_id = request.GET.get("classroom", "").strip()
    selected_classroom = None
    students = Student.objects.all()
    if classroom_id.isdigit():
        selected_classroom = Classroom.objects.select_related("grade").filter(pk=int(classroom_id)).first()
        if selected_classroom:
            students = students.filter(
                enrollment__classroom=selected_classroom, enrollment__active=True
            ).distinct()
    if query:
        students = students.filter(
            Q(name__icontains=query) | Q(school__icontains=query) | Q(study_attitude__icontains=query)
        )
    students = students.annotate(
        exam_count=Count("submissions", distinct=True),
        clinic_photo_count=Count("clinic_photos", distinct=True),
    ).prefetch_related(
        Prefetch(
            "enrollment_set",
            queryset=Enrollment.objects.filter(active=True).select_related("classroom__grade"),
            to_attr="active_enrollments",
        )
    )
    classrooms = Classroom.objects.select_related("grade").all()
    return render(request, "grading/students.html", {
        "students": students,
        "query": query,
        "classrooms": classrooms,
        "selected_classroom": selected_classroom,
    })


@staff_only
@require_GET
def student_detail(request, pk):
    student = get_object_or_404(Student, pk=pk)
    submissions = student.submissions.select_related("exam", "exam__classroom__grade")
    units = list(
        QuestionResult.objects.filter(submission__student=student)
        .values("question__unit_id", "question__unit__name")
        .annotate(total=Count("pk"), wrong=Count("pk", filter=Q(is_correct=False)))
    )
    for unit in units:
        unit["wrong_rate"] = 100 * unit["wrong"] / unit["total"]
    units.sort(key=lambda unit: (-unit["wrong_rate"], -unit["total"], unit["question__unit__name"]))
    enrollments = list(
        student.enrollment_set.filter(active=True).select_related("classroom__grade")
    )
    clinic_photos = list(
        student.clinic_photos.select_related("classroom__grade").defer("image_data")
    )
    daily_checks = list(
        student.daily_checks.select_related("classroom__grade")[:30]
    )
    check_stats = student.daily_checks.aggregate(
        total=Count("pk"),
        present=Count("pk", filter=Q(attendance=DailyCheck.Attendance.PRESENT)),
        late=Count("pk", filter=Q(attendance=DailyCheck.Attendance.LATE)),
        absent=Count("pk", filter=Q(attendance__in=[DailyCheck.Attendance.ABSENT, DailyCheck.Attendance.EXCUSED])),
        hw_done=Count("pk", filter=Q(homework=DailyCheck.Homework.DONE)),
    )
    recent_notices = list(
        student.parent_notices.select_related("classroom__grade")[:10]
    )
    return render(request, "grading/student_detail.html", {
        "student": student,
        "submissions": submissions,
        "units": units,
        "enrollments": enrollments,
        "attitude_form": StudentAttitudeForm(instance=student),
        "clinic_photos": clinic_photos,
        "daily_checks": daily_checks,
        "check_stats": check_stats,
        "recent_notices": recent_notices,
        "today": timezone.localdate(),
    })


def _safe_next_url(request, fallback):
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return next_url
    return fallback


def _parse_date(raw, default):
    if not raw:
        return default
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return default


@staff_only
@require_http_methods(["GET", "POST"])
def classroom_list(request):
    today = timezone.localdate()
    create_form = ClassroomCreateForm(request.POST or None)
    if request.method == "POST":
        if create_form.is_valid():
            try:
                classroom = create_form.save()
            except IntegrityError:
                create_form.add_error("name", "해당 학년에 같은 이름의 반이 이미 있습니다.")
            else:
                messages.success(request, f"{classroom} 반을 추가했습니다.")
                return redirect("classroom-detail", pk=classroom.pk)

    grades = list(Grade.objects.all())
    selected_grade = request.GET.get("grade", "").strip()
    classrooms_qs = Classroom.objects.select_related("grade").annotate(
        active_student_count=Count("enrollment", filter=Q(enrollment__active=True), distinct=True),
        exam_count=Count("exam", distinct=True),
        open_exam_count=Count("exam", filter=Q(exam__status=Exam.Status.OPEN), distinct=True),
        today_checked_count=Count("daily_checks", filter=Q(daily_checks__date=today), distinct=True),
        today_present_count=Count(
            "daily_checks",
            filter=Q(daily_checks__date=today, daily_checks__attendance=DailyCheck.Attendance.PRESENT),
            distinct=True,
        ),
        today_late_count=Count(
            "daily_checks",
            filter=Q(daily_checks__date=today, daily_checks__attendance=DailyCheck.Attendance.LATE),
            distinct=True,
        ),
        today_absent_count=Count(
            "daily_checks",
            filter=Q(
                daily_checks__date=today,
                daily_checks__attendance__in=[DailyCheck.Attendance.ABSENT, DailyCheck.Attendance.EXCUSED],
            ),
            distinct=True,
        ),
    )
    if selected_grade.isdigit():
        classrooms_qs = classrooms_qs.filter(grade_id=int(selected_grade))
    else:
        selected_grade = ""

    return render(request, "grading/classrooms.html", {
        "classrooms": list(classrooms_qs),
        "grades": grades,
        "selected_grade": selected_grade,
        "today": today,
        "create_form": create_form,
    })


@staff_only
@require_GET
def classroom_detail(request, pk):
    today = timezone.localdate()
    classroom = get_object_or_404(Classroom.objects.select_related("grade"), pk=pk)
    enrollments = list(
        classroom.enrollment_set.select_related("student").annotate(
            clinic_photo_count=Count("student__clinic_photos", distinct=True),
            exam_submission_count=Count(
                "student__submissions", filter=Q(student__submissions__exam__classroom=classroom), distinct=True
            ),
        ).order_by("-active", "submission_name", "pk")
    )
    today_checks = {
        check.student_id: check
        for check in DailyCheck.objects.filter(classroom=classroom, date=today)
    }
    for enrollment in enrollments:
        enrollment.today_check = today_checks.get(enrollment.student_id)

    active_enrollments = [e for e in enrollments if e.active]
    inactive_enrollments = [e for e in enrollments if not e.active]

    exams = list(
        classroom.exam_set.annotate(participant_count=Count("submissions"))
        .order_by("-created_at", "-pk")
    )
    recent_dates = list(
        DailyCheck.objects.filter(classroom=classroom)
        .values("date")
        .annotate(
            total=Count("pk"),
            present=Count("pk", filter=Q(attendance=DailyCheck.Attendance.PRESENT)),
            late=Count("pk", filter=Q(attendance=DailyCheck.Attendance.LATE)),
            absent=Count(
                "pk",
                filter=Q(attendance__in=[DailyCheck.Attendance.ABSENT, DailyCheck.Attendance.EXCUSED]),
            ),
            hw_done=Count("pk", filter=Q(homework=DailyCheck.Homework.DONE)),
        )
        .order_by("-date")[:7]
    )
    return render(request, "grading/classroom_detail.html", {
        "classroom": classroom,
        "active_enrollments": active_enrollments,
        "inactive_enrollments": inactive_enrollments,
        "exams": exams,
        "recent_dates": recent_dates,
        "today": today,
        "today_checked_count": len(today_checks),
        "add_student_form": ClassroomStudentAddForm(),
    })


@staff_only
@require_POST
def classroom_add_student(request, pk):
    classroom = get_object_or_404(Classroom.objects.select_related("grade"), pk=pk)
    form = ClassroomStudentAddForm(request.POST)
    if not form.is_valid():
        messages.error(request, "학생 이름 등 입력값을 확인해 주세요.")
        return redirect("classroom-detail", pk=classroom.pk)

    name = form.cleaned_data["name"]
    school = form.cleaned_data["school"]
    submission_name = form.cleaned_data["submission_name"] or name
    normalized = normalize_name(submission_name)

    if Enrollment.objects.filter(classroom=classroom, normalized_name=normalized).exists():
        messages.error(request, f"이 반에 '{submission_name}' 제출 이름이 이미 등록되어 있습니다.")
        return redirect("classroom-detail", pk=classroom.pk)

    with transaction.atomic():
        student = Student.objects.filter(name=name, school=school).exclude(
            enrollment__classroom=classroom
        ).first()
        if student is None:
            student = Student.objects.create(name=name, school=school)
        Enrollment.objects.create(
            classroom=classroom,
            student=student,
            submission_name=submission_name,
            active=True,
        )
    messages.success(request, f"{student.name} 학생을 {classroom}에 등록했습니다.")
    return redirect("classroom-detail", pk=classroom.pk)


@staff_only
@require_POST
def toggle_enrollment_active(request, pk, enrollment_id):
    classroom = get_object_or_404(Classroom, pk=pk)
    enrollment = get_object_or_404(
        Enrollment.objects.select_related("student"), pk=enrollment_id, classroom=classroom
    )
    enrollment.active = not enrollment.active
    enrollment.save(update_fields=["active"])
    state = "재원 중" if enrollment.active else "비재원"
    messages.success(request, f"{enrollment.student.name} 학생 상태를 '{state}'으로 변경했습니다.")
    return redirect("classroom-detail", pk=classroom.pk)


@staff_only
@require_GET
def daily_check_index(request):
    classroom_id = request.GET.get("classroom", "").strip()
    date_param = request.GET.get("date", "").strip()
    classroom = None
    if classroom_id.isdigit():
        classroom = Classroom.objects.filter(pk=int(classroom_id)).first()
    if classroom is None:
        classroom = Classroom.objects.order_by("grade__name", "name").first()
    if classroom is None:
        messages.info(request, "먼저 반을 등록한 뒤 일별 출결·숙제·클리닉 체크를 시작하세요.")
        return redirect("classroom-list")
    url = reverse("classroom-daily-check", args=[classroom.pk])
    if date_param:
        url = f"{url}?{urlencode({'date': date_param})}"
    return redirect(url)


@staff_only
@require_http_methods(["GET", "POST"])
def classroom_daily_check(request, pk):
    classroom = get_object_or_404(Classroom.objects.select_related("grade"), pk=pk)
    today = timezone.localdate()
    check_date = _parse_date(request.POST.get("date") or request.GET.get("date"), today)
    enrollments = list(
        classroom.enrollment_set.filter(active=True)
        .select_related("student")
        .order_by("submission_name", "pk")
    )

    if request.method == "POST":
        saved_count = 0
        photo_count = 0
        photo_errors = []
        valid_attendance = set(DailyCheck.Attendance.values)
        valid_homework = set(DailyCheck.Homework.values)

        with transaction.atomic():
            for enrollment in enrollments:
                student = enrollment.student
                sid = str(student.pk)
                attendance = request.POST.get(f"attendance_{sid}", DailyCheck.Attendance.PRESENT)
                if attendance not in valid_attendance:
                    attendance = DailyCheck.Attendance.PRESENT
                raw_late = request.POST.get(f"late_minutes_{sid}", "").strip()
                late_minutes = None
                if attendance == DailyCheck.Attendance.LATE and raw_late.isdigit():
                    parsed_mins = int(raw_late)
                    if 1 <= parsed_mins <= 300:
                        late_minutes = parsed_mins
                homework = request.POST.get(f"homework_{sid}", DailyCheck.Homework.UNCHECKED)
                if homework not in valid_homework:
                    homework = DailyCheck.Homework.UNCHECKED
                note = request.POST.get(f"note_{sid}", "").strip()[:255]

                DailyCheck.objects.update_or_create(
                    classroom=classroom,
                    student=student,
                    date=check_date,
                    defaults={
                        "attendance": attendance,
                        "late_minutes": late_minutes,
                        "homework": homework,
                        "note": note,
                    },
                )
                saved_count += 1

                caption = request.POST.get(f"photo_caption_{sid}", "").strip()
                for upload in request.FILES.getlist(f"photos_{sid}"):
                    try:
                        save_clinic_photo(
                            upload,
                            student=student,
                            classroom=classroom,
                            check_date=check_date,
                            caption=caption,
                        )
                        photo_count += 1
                    except ClinicPhotoError as error:
                        photo_errors.append(f"{student.name}: {error}")

        summary_msg = f"{check_date.strftime('%Y.%m.%d')} {saved_count}명 일별 체크를 저장했습니다."
        if photo_count:
            summary_msg += f" 클리닉 사진 {photo_count}장이 누적 저장되었습니다."
        messages.success(request, summary_msg)
        for err in photo_errors:
            messages.error(request, err)
        return redirect(
            f"{reverse('classroom-daily-check', args=[classroom.pk])}?{urlencode({'date': check_date.isoformat()})}"
        )

    existing_checks = {
        check.student_id: check
        for check in DailyCheck.objects.filter(classroom=classroom, date=check_date)
    }
    student_ids = [e.student_id for e in enrollments]
    day_photos_by_student = {}
    for photo in ClinicPhoto.objects.filter(student_id__in=student_ids, date=check_date).defer("image_data"):
        day_photos_by_student.setdefault(photo.student_id, []).append(photo)
    total_photos_by_student = dict(
        ClinicPhoto.objects.filter(student_id__in=student_ids)
        .values("student_id")
        .annotate(total=Count("pk"))
        .values_list("student_id", "total")
    )

    rows = []
    for enrollment in enrollments:
        student = enrollment.student
        check = existing_checks.get(student.pk)
        rows.append({
            "enrollment": enrollment,
            "student": student,
            "attendance": check.attendance if check else DailyCheck.Attendance.PRESENT,
            "late_minutes": check.late_minutes if check else None,
            "homework": check.homework if check else DailyCheck.Homework.UNCHECKED,
            "note": check.note if check else "",
            "day_photos": day_photos_by_student.get(student.pk, []),
            "total_photo_count": total_photos_by_student.get(student.pk, 0),
        })

    recent_dates = list(
        DailyCheck.objects.filter(classroom=classroom)
        .values_list("date", flat=True)
        .distinct()
        .order_by("-date")[:7]
    )
    all_classrooms = list(Classroom.objects.select_related("grade").all())
    today_photo_count = sum(len(row["day_photos"]) for row in rows)
    return render(request, "grading/daily_check.html", {
        "classroom": classroom,
        "all_classrooms": all_classrooms,
        "check_date": check_date,
        "today": today,
        "prev_date": check_date - timedelta(days=1),
        "next_date": check_date + timedelta(days=1),
        "rows": rows,
        "today_photo_count": today_photo_count,
        "has_saved_checks": bool(existing_checks),
        "recent_dates": recent_dates,
        "attendance_choices": DailyCheck.Attendance.choices,
        "homework_choices": DailyCheck.Homework.choices,
    })


@staff_only
@require_GET
def clinic_photo_image(request, photo_id):
    photo = get_object_or_404(ClinicPhoto, pk=photo_id)
    response = HttpResponse(bytes(photo.image_data), content_type=photo.content_type)
    response["Content-Disposition"] = "inline"
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, max-age=3600"
    return response


@staff_only
@require_POST
def delete_clinic_photo(request, photo_id):
    photo = get_object_or_404(ClinicPhoto, pk=photo_id)
    student_id = photo.student_id
    photo.delete()
    messages.success(request, "클리닉 사진을 삭제했습니다.")
    return redirect(_safe_next_url(request, f"{reverse('student-detail', args=[student_id])}#clinic-photos"))


@staff_only
@require_POST
def student_upload_clinic_photo(request, pk):
    student = get_object_or_404(Student, pk=pk)
    uploads = request.FILES.getlist("photos")
    if not uploads:
        messages.error(request, "업로드할 클리닉 사진을 선택해 주세요.")
        return redirect(f"{reverse('student-detail', args=[student.pk])}#clinic-photos")

    check_date = _parse_date(request.POST.get("date"), timezone.localdate())
    caption = request.POST.get("caption", "").strip()
    classroom = None
    classroom_id = request.POST.get("classroom", "").strip()
    if classroom_id.isdigit():
        classroom = Classroom.objects.filter(pk=int(classroom_id)).first()

    saved = 0
    for upload in uploads:
        try:
            save_clinic_photo(
                upload,
                student=student,
                classroom=classroom,
                check_date=check_date,
                caption=caption,
            )
            saved += 1
        except ClinicPhotoError as error:
            messages.error(request, str(error))
    if saved:
        messages.success(request, f"클리닉 사진 {saved}장을 추가했습니다.")
    return redirect(f"{reverse('student-detail', args=[student.pk])}#clinic-photos")


@staff_only
@require_POST
def update_student_attitude(request, pk):
    student = get_object_or_404(Student, pk=pk)
    form = StudentAttitudeForm(request.POST, instance=student)
    if form.is_valid():
        updated = form.save(commit=False)
        updated.study_attitude = updated.study_attitude.strip()
        updated.study_attitude_updated_at = timezone.now()
        updated.save(update_fields=["study_attitude", "study_attitude_updated_at"])
        messages.success(request, f"{student.name} 학생의 평소 학습태도를 저장했습니다.")
    else:
        messages.error(request, "평소 학습태도 입력을 확인해 주세요.")
    return redirect(_safe_next_url(request, reverse("student-detail", args=[student.pk])))


@staff_only
@require_http_methods(["GET", "POST"])
def notice_composer(request):
    default_template = get_or_create_default_template()
    templates = list(NoticeTemplate.objects.all())
    classrooms = list(Classroom.objects.select_related("grade").all())
    today = timezone.localdate()

    params = request.POST if request.method == "POST" else request.GET
    classroom_id = params.get("classroom", "").strip()
    student_id = params.get("student", "").strip()
    template_id = params.get("template", "").strip()
    period_start = _parse_date(params.get("start"), today - timedelta(days=6))
    period_end = _parse_date(params.get("end"), today)
    if period_start > period_end:
        period_start, period_end = period_end, period_start

    selected_classroom = None
    if classroom_id.isdigit():
        selected_classroom = Classroom.objects.select_related("grade").filter(pk=int(classroom_id)).first()

    if selected_classroom:
        students = list(
            Student.objects.filter(
                enrollment__classroom=selected_classroom, enrollment__active=True
            ).distinct().order_by("name", "pk")
        )
    else:
        students = list(Student.objects.order_by("name", "pk"))

    selected_student = None
    if student_id.isdigit():
        selected_student = Student.objects.filter(pk=int(student_id)).first()
    if selected_student is None and students:
        selected_student = students[0]

    selected_template = None
    if template_id.isdigit():
        selected_template = NoticeTemplate.objects.filter(pk=int(template_id)).first()
    if selected_template is None:
        selected_template = default_template

    values = None
    summary = None
    draft_title = ""
    draft_content = ""
    if selected_student:
        values, summary = build_student_notice_context(
            selected_student, selected_classroom, period_start, period_end
        )
        draft_title = f"{selected_student.name} 학습 안내문 ({values['기간']})"
        draft_content = render_notice_template(selected_template.body, values)

    if request.method == "POST" and request.POST.get("action") == "save_notice":
        title = request.POST.get("title", "").strip()[:150] or draft_title
        content = request.POST.get("content", "").strip()
        if not selected_student or not content:
            messages.error(request, "학생과 안내문 내용을 확인해 주세요.")
            draft_title = title
            draft_content = content
        else:
            ParentNotice.objects.create(
                student=selected_student,
                classroom=selected_classroom,
                template=selected_template,
                period_start=period_start,
                period_end=period_end,
                title=title,
                content=content,
            )
            messages.success(request, f"{selected_student.name} 학생 학부모 안내문을 저장했습니다.")
            query = urlencode({
                "classroom": selected_classroom.pk if selected_classroom else "",
                "student": selected_student.pk,
                "template": selected_template.pk,
                "start": period_start.isoformat(),
                "end": period_end.isoformat(),
            })
            return redirect(f"{reverse('notice-composer')}?{query}")

    saved_notices_qs = ParentNotice.objects.select_related("student", "classroom__grade")
    if selected_student:
        saved_notices_qs = saved_notices_qs.filter(student=selected_student)
    elif selected_classroom:
        saved_notices_qs = saved_notices_qs.filter(classroom=selected_classroom)
    saved_notices = list(saved_notices_qs[:10])

    return render(request, "grading/notice_composer.html", {
        "classrooms": classrooms,
        "students": students,
        "selected_classroom": selected_classroom,
        "selected_student": selected_student,
        "period_start": period_start,
        "period_end": period_end,
        "templates": templates,
        "selected_template": selected_template,
        "template_form": NoticeTemplateForm(instance=selected_template),
        "new_template_form": NoticeTemplateForm(initial={"body": default_template.body}),
        "placeholders": TEMPLATE_PLACEHOLDERS,
        "summary": summary,
        "draft_title": draft_title,
        "draft_content": draft_content,
        "saved_notices": saved_notices,
        "liner_configured": bool(settings.LINER_API_KEY),
    })


@staff_only
@require_POST
def polish_parent_notice(request):
    content = request.POST.get("content", "").strip()
    student_name = request.POST.get("student_name", "").strip()[:60] or "학생"
    if not content:
        return JsonResponse({"error": "다듬을 안내문 내용을 먼저 작성해 주세요."}, status=422)
    if len(content) > 12000:
        return JsonResponse({"error": "안내문 내용이 너무 깁니다."}, status=422)
    try:
        polished = polish_notice_with_liner(content, student_name)
    except ExtractionError as error:
        return JsonResponse({"error": str(error)}, status=422)
    return JsonResponse({"content": polished})


@staff_only
@require_POST
def save_notice_template(request):
    template_id = request.POST.get("template_id", "").strip()
    instance = None
    if template_id.isdigit():
        instance = NoticeTemplate.objects.filter(pk=int(template_id)).first()
    form = NoticeTemplateForm(request.POST, instance=instance)
    if form.is_valid():
        with transaction.atomic():
            template = form.save()
            if template.is_default:
                NoticeTemplate.objects.exclude(pk=template.pk).update(is_default=False)
        messages.success(request, f"'{template.name}' 템플릿을 저장했습니다.")
        query_params = {}
        for key in ("classroom", "student", "start", "end"):
            value = request.POST.get(key, "").strip()
            if value:
                query_params[key] = value
        query_params["template"] = str(template.pk)
        return redirect(f"{reverse('notice-composer')}?{urlencode(query_params)}")
    messages.error(request, "템플릿 이름과 내용을 확인해 주세요. (같은 이름의 템플릿은 중복 등록할 수 없습니다.)")
    return redirect(_safe_next_url(request, reverse("notice-composer")))


@staff_only
@require_POST
def delete_parent_notice(request, notice_id):
    notice = get_object_or_404(ParentNotice, pk=notice_id)
    notice.delete()
    messages.success(request, "저장된 학부모 안내문을 삭제했습니다.")
    return redirect(_safe_next_url(request, reverse("notice-composer")))


@staff_only
@require_GET
def submission_detail(request, pk, submission_id):
    submission = get_object_or_404(
        Submission.objects.select_related("student", "exam"), exam_id=pk, pk=submission_id
    )
    return render(request, "grading/submission_detail.html", {
        "submission": submission,
        "results": submission.results.select_related("question__unit"),
        "result_url": request.build_absolute_uri(reverse("student-result", args=[make_result_token(submission)])),
    })


@staff_only
@require_http_methods(["GET", "POST"])
def delete_submission(request, pk, submission_id):
    if request.method == "POST":
        with transaction.atomic():
            exam = get_object_or_404(Exam.objects.select_for_update(), pk=pk)
            submission = get_object_or_404(exam.submissions, pk=submission_id)
            RevokedSubmissionToken.objects.create(exam=exam, request_id=submission.request_id)
            submission.results.all().delete()
            submission.delete()
        messages.success(request, "답안 제출 기록을 삭제했습니다.")
        return redirect("exam-results", pk=pk)

    submission = get_object_or_404(
        Submission.objects.select_related("exam__classroom__grade"), exam_id=pk, pk=submission_id,
    )
    return render(request, "grading/delete_submission.html", {"submission": submission})


@never_cache
@require_http_methods(["GET", "POST"])
def student_exam(request, public_id):
    exam = get_object_or_404(Exam, public_id=public_id)
    if exam.status == Exam.Status.DRAFT:
        raise Http404
    remembered = request.session.get("grading_results", {}).get(str(exam.public_id))
    previous = find_result_submission(remembered) if remembered else None
    result_url = None
    if previous and previous.exam_id == exam.pk:
        result_url = reverse("student-result", args=[remembered])
    if request.method == "GET":
        if exam.status == Exam.Status.CLOSED:
            return render(request, "grading/student_closed.html", {"exam": exam, "result_url": result_url})
        form = SubmissionForm(exam.question_count, initial={"token": make_submission_token(exam)})
        return render(request, "grading/student_exam.html", {"exam": exam, "form": form, "result_url": result_url})

    form = SubmissionForm(exam.question_count, request.POST)
    status = 400
    if form.is_valid():
        try:
            request_id = read_submission_token(exam, form.cleaned_data["token"])
            submission = submit_answers(
                exam.pk, request_id, form.cleaned_data["student_name"], form.answers(),
                expected_version=exam.review_version,
            )
        except Exam.DoesNotExist:
            raise Http404
        except SubmissionError as error:
            status = 409
            form.add_error(None, str(error))
        except OperationalError as error:
            if "locked" not in str(error).lower():
                raise
            status = 503
            form.add_error(None, "제출이 몰리고 있습니다. 잠시 후 같은 화면에서 다시 제출해 주세요.")
        else:
            return render_student_result(request, submission, make_result_token(submission))
    elif form.errors.get("token"):
        form.add_error(None, "제출 화면을 새로 연 뒤 다시 제출해 주세요.")

    return render(request, "grading/student_exam.html", {
        "exam": exam, "form": form, "result_url": result_url,
    }, status=status)


@never_cache
@require_GET
def student_result(request, token):
    submission = find_result_submission(token)
    if submission is None:
        raise Http404
    return render_student_result(request, submission, token)


def find_result_submission(token):
    try:
        data = signing.loads(token, salt=RESULT_SALT)
        submission_id = int(data["submission"])
        request_id = UUID(data["request"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None
    return Submission.objects.select_related("exam").filter(pk=submission_id, request_id=request_id).first()


def render_student_result(request, submission, token):
    remembered = request.session.get("grading_results", {})
    remembered[str(submission.exam.public_id)] = token
    request.session["grading_results"] = dict(list(remembered.items())[-100:])
    return render(request, "grading/student_result.html", {
        "exam": submission.exam, "wrong_count": submission.wrong_count,
        "results": list(submission.results.values_list("question__number", "is_correct")),
        "result_url": request.build_absolute_uri(reverse("student-result", args=[token])),
    })
