import re
import unicodedata
import uuid

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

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
