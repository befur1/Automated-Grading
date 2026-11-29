import re
import unicodedata

from django import forms
from django.core.exceptions import ValidationError

from .models import MAX_QUESTIONS, UNIT_NAME_MAX_LENGTH, Exam, clean_unit_name

NEW_UNIT = "new"
ANSWERS_PER_GROUP = 5


def parse_choices(value, *, allow_unanswered=False):
    value = unicodedata.normalize("NFKC", value).strip()
    if allow_unanswered and value == "0":
        return value
    if not re.fullmatch(r"[1-5]{1,5}", value) or len(set(value)) != len(value):
        hint = " 미응답은 0을 입력하세요." if allow_unanswered else ""
        raise ValidationError(f"1~5 사이의 번호를 중복 없이 입력하세요.{hint}")
    return "".join(sorted(value))


class ExamForm(forms.ModelForm):
    class Meta:
        model = Exam
        fields = ["classroom", "title", "question_count"]
        widgets = {"title": forms.TextInput(attrs={"placeholder": "예: 중3 생태계 단원평가"})}


class ReviewForm(forms.Form):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    title = forms.CharField(label="시험지명", max_length=150, required=False)
    question_count = forms.IntegerField(
        label="문항 수", min_value=1, max_value=MAX_QUESTIONS, required=False,
    )

    def __init__(self, exam, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exam = exam
        self.initial["version"] = exam.review_version
        self.initial["title"] = exam.title
        self.initial["question_count"] = exam.question_count
        self.has_submissions = exam.submissions.exists()
        if self.has_submissions:
            self.fields["question_count"].disabled = True
        units = exam.classroom.grade.unit_set.all()
        choices = [
            ("", "단원 선택"),
            *((str(unit.pk), unit.name) for unit in units),
            (NEW_UNIT, "새 단원 추가"),
        ]
        existing = {question.number: question for question in exam.questions.all()}
        count = exam.question_count
        resize = self.is_bound and self.data.get("action") == "resize" and not self.has_submissions
        if resize:
            self.data = self.data.copy()
            try:
                requested = self.fields["question_count"].clean(self.data.get("question_count"))
            except ValidationError:
                requested = None
            if requested is not None:
                count = min(count, requested)
        self.numbers = range(1, count + 1)
        for number in self.numbers:
            question = existing.get(number)
            answer = question.answer if question else ""
            unit_id = str(question.unit_id) if question and question.unit_id else ""
            self.fields[f"answer_{number}"] = forms.CharField(
                label=f"{number}번 정답",
                required=False,
                max_length=5,
                initial=answer,
                widget=forms.TextInput(attrs={"inputmode": "numeric", "placeholder": "예: 3 또는 13"}),
            )
            self.fields[f"unit_{number}"] = forms.ChoiceField(
                label=f"{number}번 단원",
                required=False,
                choices=choices,
                initial=unit_id,
            )
            self.fields[f"new_unit_{number}"] = forms.CharField(
                label=f"{number}번 새 단원명",
                required=False,
                max_length=UNIT_NAME_MAX_LENGTH,
                widget=forms.TextInput(attrs={"placeholder": "새 단원명"}),
            )
            if resize:
                self.data.setdefault(f"answer_{number}", answer)
                self.data.setdefault(f"unit_{number}", unit_id)

    def clean(self):
        data = super().clean()
        data["title"] = data.get("title") or self.exam.title
        for number in self.numbers:
            name = f"answer_{number}"
            if data.get(name):
                try:
                    data[name] = parse_choices(data[name])
                except ValidationError as error:
                    self.add_error(name, error)
            if data.get(f"unit_{number}") == NEW_UNIT:
                field = f"new_unit_{number}"
                if field in data:
                    data[field] = clean_unit_name(data[field])
                    if not data[field] or len(data[field]) > UNIT_NAME_MAX_LENGTH:
                        self.add_error(field, "새 단원명을 120자 이내로 입력하세요.")

        action = self.data.get("action")
        if action == "resize" and self.has_submissions:
            self.add_error("question_count", "제출된 답안이 있으면 문항 수를 변경할 수 없습니다.")
        if "question_count" in data:
            count = data["question_count"]
            if action == "resize" and count is None:
                self.add_error("question_count", "문항 수를 입력하세요.")
            if action != "resize" and count not in {None, self.exam.question_count}:
                self.add_error("question_count", "문항 수를 변경하려면 문항 수 적용을 누르세요.")
        if action == "publish" or (self.exam.status != Exam.Status.DRAFT and action != "resize"):
            for number in self.numbers:
                for name in (f"answer_{number}", f"unit_{number}"):
                    if name in data and not data[name]:
                        self.add_error(name, "세션을 열려면 이 항목을 입력하세요.")
        return data

    def rows(self):
        return [
            (number, self[f"answer_{number}"], self[f"unit_{number}"], self[f"new_unit_{number}"])
            for number in self.numbers
        ]


class SessionActionForm(forms.Form):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    submission_count = forms.IntegerField(min_value=0, required=False, widget=forms.HiddenInput)


class SubmissionForm(forms.Form):
    student_name = forms.CharField(
        label="이름", max_length=60, widget=forms.TextInput(attrs={"autocomplete": "name"})
    )
    token = forms.CharField(max_length=200, widget=forms.HiddenInput)

    def __init__(self, count, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_sizes = {}
        for start in range(1, count + 1, ANSWERS_PER_GROUP):
            end = min(start + ANSWERS_PER_GROUP - 1, count)
            size = end - start + 1
            name = f"answers_{start}"
            self.group_sizes[name] = size
            self.fields[name] = forms.CharField(
                label=f"{start}–{end}번" if size > 1 else f"{start}번",
                max_length=64,
                error_messages={"required": "이 묶음의 답안을 입력하세요."},
                widget=forms.TextInput(attrs={
                    "autocomplete": "off", "autocapitalize": "off", "spellcheck": "false",
                    "placeholder": "12345"[:size], "data-answer-group": "",
                }),
            )

    def clean(self):
        data = super().clean()
        for name, size in self.group_sizes.items():
            if name not in data:
                continue
            value = unicodedata.normalize("NFKC", data[name]).strip()
            if "/" in value:
                answers = value.split("/")
            else:
                answers = list(value) if size > 1 else [value]
            if len(answers) != size:
                self.add_error(name, f"이 칸에는 {size}문항의 답을 입력하세요.")
                continue
            try:
                data[name] = [parse_choices(answer, allow_unanswered=True) for answer in answers]
            except ValidationError as error:
                self.add_error(name, error)
        return data

    def groups(self):
        return [self[name] for name in self.group_sizes]

    def answers(self):
        return [answer for name in self.group_sizes for answer in self.cleaned_data[name]]
