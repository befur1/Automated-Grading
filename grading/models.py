import re
import unicodedata
import uuid

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

MAX_QUESTIONS = 200
UNIT_NAME_MAX_LENGTH = 120


def normalize_name(value):
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def clean_unit_name(value):
    text = " ".join(unicodedata.normalize("NFKC", value).split())
    return re.sub(r"^\d+\s*[.)]\s*", "", text)


def normalize_unit(value):
    return clean_unit_name(value).casefold().replace(" ", "")


class Grade(models.Model):
    name = models.CharField("학년명", max_length=30, unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name = verbose_name_plural = "학년"

    def __str__(self):
        return self.name


class Classroom(models.Model):
    name = models.CharField("반 이름", max_length=60)
    grade = models.ForeignKey(Grade, models.PROTECT, verbose_name="학년")

    class Meta:
        ordering = ["grade__name", "name"]
        constraints = [
            models.UniqueConstraint(fields=["grade", "name"], name="unique_classroom_name")
        ]
        verbose_name = verbose_name_plural = "반"

    def __str__(self):
        return f"{self.grade} {self.name}"


class Student(models.Model):
    name = models.CharField("학생 이름", max_length=60)
    school = models.CharField("학교", max_length=60, blank=True)
    study_attitude = models.TextField("평소 학습태도", blank=True, default="")
    study_attitude_updated_at = models.DateTimeField("학습태도 수정일", null=True, blank=True)

    class Meta:
        ordering = ["name", "pk"]
        verbose_name = verbose_name_plural = "학생"

    def __str__(self):
        return self.name


class Enrollment(models.Model):
    classroom = models.ForeignKey(Classroom, models.PROTECT, verbose_name="반")
    student = models.ForeignKey(Student, models.PROTECT, verbose_name="학생")
    submission_name = models.CharField("시험에 입력할 이름", max_length=60)
    normalized_name = models.CharField(max_length=250, editable=False)
    active = models.BooleanField("재원 중", default=True)

    class Meta:
        ordering = ["submission_name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["classroom", "normalized_name"], name="unique_enrollment_submission_name"
            ),
            models.UniqueConstraint(
                fields=["classroom", "student"], name="unique_enrollment_student"
            ),
        ]
        verbose_name = verbose_name_plural = "반별 명단"

    def __str__(self):
        return self.submission_name

    def clean(self):
        if not self.classroom_id or not self.submission_name:
            return
        normalized = normalize_name(self.submission_name)
        if Enrollment.objects.filter(
            classroom=self.classroom, normalized_name=normalized
        ).exclude(pk=self.pk).exists():
            raise ValidationError({"submission_name": "이 반에 같은 제출 이름이 있습니다."})

    def save(self, *args, **kwargs):
        self.normalized_name = normalize_name(self.submission_name)
        if kwargs.get("update_fields") is not None and "submission_name" in kwargs["update_fields"]:
            kwargs["update_fields"] = {*kwargs["update_fields"], "normalized_name"}
        super().save(*args, **kwargs)


class Unit(models.Model):
    grade = models.ForeignKey(Grade, models.PROTECT, verbose_name="학년")
    name = models.CharField("단원명", max_length=UNIT_NAME_MAX_LENGTH)
    normalized_name = models.CharField(max_length=300, editable=False)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["grade", "normalized_name"], name="unique_grade_unit")
        ]
        verbose_name = verbose_name_plural = "단원"

    def __str__(self):
        return self.name

    def clean(self):
        if not self.grade_id or not self.name:
            return
        normalized = normalize_unit(self.name)
        if not normalized:
            raise ValidationError({"name": "목차 번호 외에 단원명을 입력하세요."})
        if Unit.objects.filter(grade=self.grade, normalized_name=normalized).exclude(pk=self.pk).exists():
            raise ValidationError({"name": "이 학년에 같은 단원이 있습니다."})

    def save(self, *args, **kwargs):
        self.normalized_name = normalize_unit(self.name)
        if kwargs.get("update_fields") is not None and "name" in kwargs["update_fields"]:
            kwargs["update_fields"] = {*kwargs["update_fields"], "normalized_name"}
        super().save(*args, **kwargs)


class Exam(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "초안"
        OPEN = "open", "접수 중"
        CLOSED = "closed", "마감"

    classroom = models.ForeignKey(Classroom, models.PROTECT, verbose_name="반")
    title = models.CharField("시험지명", max_length=150)
    question_count = models.PositiveSmallIntegerField(
        "문항 수", validators=[MinValueValidator(1), MaxValueValidator(MAX_QUESTIONS)]
    )
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.DRAFT)
    review_version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        permissions = [("operate_exams", "시험을 열고 채점 결과를 조회할 수 있음")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(question_count__gte=1, question_count__lte=MAX_QUESTIONS),
                name="valid_exam_question_count",
            ),
        ]

    def __str__(self):
        return self.title


class Question(models.Model):
    exam = models.ForeignKey(Exam, models.PROTECT, related_name="questions")
    number = models.PositiveSmallIntegerField()
    answer = models.CharField(max_length=5, blank=True)
    unit = models.ForeignKey(Unit, models.PROTECT, null=True, blank=True)

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["exam", "number"], name="unique_exam_question")
        ]


class Submission(models.Model):
    exam = models.ForeignKey(Exam, models.PROTECT, related_name="submissions")
    student = models.ForeignKey(Student, models.PROTECT, related_name="submissions")
    request_id = models.UUIDField(unique=True, editable=False)
    submitted_name = models.CharField(max_length=60)
    wrong_count = models.PositiveSmallIntegerField()
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-submitted_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["exam", "student"], name="one_submission_per_student")
        ]


class RevokedSubmissionToken(models.Model):
    request_id = models.UUIDField(primary_key=True, editable=False)
    exam = models.ForeignKey(Exam, models.CASCADE)


class QuestionResult(models.Model):
    submission = models.ForeignKey(Submission, models.PROTECT, related_name="results")
    question = models.ForeignKey(Question, models.PROTECT)
    response = models.CharField(max_length=5)
    is_correct = models.BooleanField()

    class Meta:
        ordering = ["question__number"]
        constraints = [
            models.UniqueConstraint(
                fields=["submission", "question"], name="one_result_per_question"
            )
        ]


class DailyCheck(models.Model):
    class Attendance(models.TextChoices):
        PRESENT = "present", "출석"
        LATE = "late", "지각"
        ABSENT = "absent", "결석"
        EXCUSED = "excused", "사유결석"

    class Homework(models.TextChoices):
        DONE = "done", "완료"
        PARTIAL = "partial", "미흡"
        MISSING = "missing", "미제출"
        UNCHECKED = "unchecked", "미확인"

    classroom = models.ForeignKey(
        Classroom, models.PROTECT, related_name="daily_checks", verbose_name="반"
    )
    student = models.ForeignKey(
        Student, models.PROTECT, related_name="daily_checks", verbose_name="학생"
    )
    date = models.DateField("날짜", default=timezone.localdate)
    attendance = models.CharField(
        "출결", max_length=12, choices=Attendance.choices, default=Attendance.PRESENT
    )
    late_minutes = models.PositiveSmallIntegerField(
        "지각(분)",
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(300)],
    )
    homework = models.CharField(
        "숙제", max_length=12, choices=Homework.choices, default=Homework.UNCHECKED
    )
    note = models.CharField("당일 메모", max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "student__name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["classroom", "student", "date"],
                name="unique_daily_check_per_student",
            )
        ]
        verbose_name = verbose_name_plural = "일별 출결·숙제 체크"

    def __str__(self):
        return f"{self.date} {self.classroom} {self.student}"


class ClinicPhoto(models.Model):
    student = models.ForeignKey(
        Student, models.PROTECT, related_name="clinic_photos", verbose_name="학생"
    )
    classroom = models.ForeignKey(
        Classroom,
        models.PROTECT,
        null=True,
        blank=True,
        related_name="clinic_photos",
        verbose_name="반",
    )
    date = models.DateField("날짜", default=timezone.localdate)
    caption = models.CharField("메모", max_length=150, blank=True)
    filename = models.CharField("파일명", max_length=150, blank=True)
    content_type = models.CharField(max_length=40)
    image_data = models.BinaryField()
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-uploaded_at", "-pk"]
        verbose_name = verbose_name_plural = "클리닉 사진"

    def __str__(self):
        return f"{self.date} {self.student} 클리닉 사진"


class NoticeTemplate(models.Model):
    name = models.CharField("템플릿 이름", max_length=100, unique=True)
    body = models.TextField("템플릿 내용")
    is_default = models.BooleanField("기본 템플릿", default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_default", "name", "pk"]
        verbose_name = verbose_name_plural = "안내문 템플릿"

    def __str__(self):
        return self.name


class ParentNotice(models.Model):
    student = models.ForeignKey(
        Student, models.PROTECT, related_name="parent_notices", verbose_name="학생"
    )
    classroom = models.ForeignKey(
        Classroom,
        models.PROTECT,
        null=True,
        blank=True,
        related_name="parent_notices",
        verbose_name="반",
    )
    template = models.ForeignKey(
        NoticeTemplate,
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="notices",
        verbose_name="사용 템플릿",
    )
    period_start = models.DateField("조회 시작일")
    period_end = models.DateField("조회 종료일")
    title = models.CharField("제목", max_length=150)
    content = models.TextField("안내문 내용")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = verbose_name_plural = "학부모 안내문"

    def __str__(self):
        return f"{self.student} · {self.title}"
