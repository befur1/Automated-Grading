import csv
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from grading.models import Classroom, Enrollment, Grade, Student, normalize_name


COLUMNS = ("학년", "반", "이름", "학교", "재원")
COLUMN_LIMITS = (30, 60, 60, 60)


class Command(BaseCommand):
    help = "학년, 반, 이름, 학교, 재원 열이 있는 CSV로 반별 명단을 등록합니다."

    def add_arguments(self, parser):
        parser.add_argument("source", type=Path)
        parser.add_argument("--dry-run", action="store_true", help="검사만 하고 저장하지 않습니다.")

    def handle(self, *args, **options):
        added = updated = existing = 0
        seen = set()
        try:
            with options["source"].open(encoding="utf-8-sig", newline="") as source, transaction.atomic():
                reader = csv.reader(source, strict=True)
                if tuple(next(reader, ())) != COLUMNS:
                    raise CommandError("CSV 첫 줄은 학년,반,이름,학교,재원이어야 합니다.")

                for row in reader:
                    if not row or not any(value.strip() for value in row):
                        continue
                    line = reader.line_num
                    if len(row) != len(COLUMNS):
                        raise CommandError(f"{line}행: 다섯 열이 필요합니다.")
                    grade_name, classroom_name, name, school, status = (value.strip() for value in row)
                    for column, value, limit in zip(COLUMNS, (grade_name, classroom_name, name, school), COLUMN_LIMITS):
                        if len(value) > limit or (column != "학교" and not value):
                            raise CommandError(f"{line}행: {column} 값을 확인하세요.")
                    if status not in ("재원", "비재원"):
                        raise CommandError(f"{line}행: 재원 열에는 재원 또는 비재원을 입력하세요.")

                    normalized = normalize_name(name)
                    if not normalized or len(normalized) > 250:
                        raise CommandError(f"{line}행: 제출 이름을 확인하세요.")
                    key = (grade_name, classroom_name, normalized)
                    if key in seen:
                        raise CommandError(f"{line}행: CSV의 같은 반에 제출 이름이 중복됩니다.")
                    seen.add(key)

                    grade, _ = Grade.objects.get_or_create(name=grade_name)
                    classroom, _ = Classroom.objects.get_or_create(grade=grade, name=classroom_name)
                    enrollment = Enrollment.objects.select_related("student").filter(
                        classroom=classroom, normalized_name=normalized
                    ).first()
                    if enrollment is None:
                        student = Student.objects.create(name=name, school=school)
                        Enrollment.objects.create(
                            classroom=classroom, student=student, submission_name=name, active=status == "재원"
                        )
                        added += 1
                        continue

                    student = enrollment.student
                    if normalize_name(student.name) != normalized or (
                        school and student.school and normalize_name(student.school) != normalize_name(school)
                    ):
                        raise CommandError(f"{line}행: 기존 반별 명단과 이름 또는 학교가 다릅니다.")
                    if school and not student.school:
                        student.school = school
                        student.save(update_fields=["school"])
                        updated += 1
                    else:
                        existing += 1
                if not seen:
                    raise CommandError("등록할 행이 없습니다.")
                if options["dry_run"]:
                    transaction.set_rollback(True)
        except (OSError, UnicodeError, csv.Error) as error:
            raise CommandError("UTF-8 CSV 파일을 읽을 수 없습니다.") from error

        action = "검사 완료 (저장하지 않음)" if options["dry_run"] else "가져오기 완료"
        self.stdout.write(self.style.SUCCESS(
            f"{action}: 새 반별 명단 {added}명, 빈 학교 보완 {updated}명, 기존 명단 {existing}명."
        ))
