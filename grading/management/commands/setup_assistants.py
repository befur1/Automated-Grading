from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand

ROSTER_MODELS = [
    "grade",
    "classroom",
    "student",
    "enrollment",
    "unit",
    "dailycheck",
    "clinicphoto",
    "noticetemplate",
    "parentnotice",
]


class Command(BaseCommand):
    help = "조교 그룹에 명단·단원 관리 및 시험 운영 권한을 부여합니다."

    def handle(self, *args, **options):
        group, _ = Group.objects.get_or_create(name="조교")
        codenames = ["operate_exams"] + [
            f"{action}_{model}"
            for model in ROSTER_MODELS
            for action in ("view", "add", "change")
        ]
        permissions = Permission.objects.filter(
            content_type__app_label="grading", codename__in=codenames
        )
        group.permissions.set(permissions)
        self.stdout.write(self.style.SUCCESS("조교 그룹이 준비되었습니다."))
