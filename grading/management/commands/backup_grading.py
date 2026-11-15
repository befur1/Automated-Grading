import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "운영 중인 SQLite DB에서 검증된 백업 파일을 생성합니다."

    def add_arguments(self, parser):
        parser.add_argument("destination", type=Path)

    def handle(self, *args, **options):
        database = settings.DATABASES["default"]
        if database["ENGINE"] != "django.db.backends.sqlite3":
            raise CommandError("SQLite 전용 명령입니다. PostgreSQL 백업에는 pg_dump를 사용하세요.")
        source = Path(database["NAME"]).resolve()
        destination = options["destination"].expanduser().resolve()
        if not source.is_file():
            raise CommandError("백업할 SQLite 파일이 없습니다.")
        if destination.exists():
            raise CommandError("출력 경로에 파일이 이미 있습니다.")

        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent) as backup_file:
                with (
                    closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original,
                    closing(sqlite3.connect(backup_file.name)) as backup,
                ):
                    original.backup(backup, pages=128)
                    if backup.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise CommandError("생성한 백업 파일을 검증하지 못했습니다.")
                os.link(backup_file.name, destination)
        except (OSError, sqlite3.Error) as error:
            raise CommandError(f"백업 실패 – {error}") from error
        self.stdout.write(self.style.SUCCESS(f"백업 완료 – {destination}"))
