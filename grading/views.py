from datetime import timedelta
from functools import wraps
from statistics import mean, median
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import OperationalError, transaction
from django.db.models import Count, Prefetch, Q
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .extraction import ExtractionError, PROMPTS, extract_rows, parse_pasted_table, prepare_review
from .forms import ExamForm, ReviewForm, SessionActionForm, SubmissionForm
from .models import Enrollment, Exam, Question, QuestionResult, RevokedSubmissionToken, Student, Submission
from .services import (
    ReviewConflict,
    SubmissionError,
    RESULT_SALT,
    make_result_token,
    make_submission_token,
    read_submission_token,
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
        form = ExamForm()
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
    students = Student.objects.all()
    if query:
        students = students.filter(Q(name__icontains=query) | Q(school__icontains=query))
    students = students.annotate(exam_count=Count("submissions")).prefetch_related(
        Prefetch(
            "enrollment_set",
            queryset=Enrollment.objects.filter(active=True).select_related("classroom__grade"),
            to_attr="active_enrollments",
        )
    )
    return render(request, "grading/students.html", {"students": students, "query": query})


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
    return render(request, "grading/student_detail.html", {
        "student": student, "submissions": submissions, "units": units,
    })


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
