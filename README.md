# Automated-Grading

과학 학원 조교를 위한 시험 채점 웹 앱입니다. 조교는 계정으로, 학생은 시험 링크와 명단의 이름으로 접속합니다. 로컬 개발은 SQLite, Render 배포는 Neon PostgreSQL을 사용합니다.

## 로컬 실행

Python 3.11 이상을 사용합니다.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py setup_assistants
python manage.py createsuperuser
python manage.py runserver
```

1. 관리자 계정으로 로그인해 **학원 정보**에서 학년 → 반 → 학생·반별 명단 → 단원을 등록합니다. 학생 등록 시 학교를 함께 입력할 수 있습니다. 동명이인은 반별 명단의 **시험에 입력할 이름**을 구분해 학생에게 안내합니다.
2. 관리자 화면에서 조교마다 사용자를 추가합니다. 각 계정에 **스태프 권한**과 **조교** 그룹을 지정합니다. 같은 학원 조교는 전체 반의 명단, 시험, 결과를 관리합니다.
3. **시험 만들기**에서 반·시험지명·문항 수를 정합니다. 복사한 표 셀이나 스크린샷을 **단원표**, **정답표** 칸에 붙여넣고 **표 읽기**를 누릅니다. 검수 중 **문항 수 적용**으로 초안의 문항 수를 변경할 수 있습니다. 새 단원명은 검수 후 초안을 저장하거나 세션을 열 때 학년의 단원 목록에 등록됩니다. 복수 정답은 `13`처럼 붙여 입력합니다.
4. **세션 열기**를 눌러 링크를 공유합니다. 학생은 5문항당 한 칸에 `12345`처럼 이어서 입력합니다. `12345, 34123`처럼 쉼표나 줄바꿈으로 구분하면 여러 칸에 한 번에 붙여넣을 수 있습니다. 미응답은 `0`을 적고, 복수 응답이 있는 묶음은 `1/13/3/4/5`처럼 문항마다 `/`로 구분합니다.
5. **시험**에서 제출 인원과 학생별 오답 수, 평균, 중위값을 조회합니다. **학생**에서는 시험지명별 오답 수와 단원별 누적 오답률을 볼 수 있습니다.

엑셀이나 구글 스프레드시트에서 `번호`와 `단원명` 또는 `정답` 열을 복사하면 이 서버에서 읽습니다. 이미지 읽기는 최대 8MB의 PNG·JPG를 지원하며 서버 환경변수 `GEMINI_API_KEY`가 필요합니다. 기본 모델은 `gemini-3.6-flash`이며 `GEMINI_MODEL`로 설정할 수 있습니다. 앱은 붙여넣은 이미지를 요청 처리 중에만 사용합니다. 검수 표에 직접 입력해 세션을 열 수도 있습니다.

명단을 한꺼번에 등록하려면 UTF-8 CSV 첫 줄을 `학년,반,이름,학교,재원`으로 작성합니다. 학교는 비울 수 있고 재원 열에는 `재원` 또는 `비재원`을 입력합니다. CSV는 개인 정보가 포함되므로 Git에 올리지 않습니다. 명령은 현재 연결한 DB에 적용됩니다. 같은 반에서 같은 제출 이름으로 다시 가져오면 중복 등록하지 않고, 기존 학교가 비어 있을 때만 채웁니다. 기존 재원 상태는 **반별 명단**에서 수정합니다.

```sh
python manage.py import_roster roster.local.csv --dry-run
python manage.py import_roster roster.local.csv
```

## 통합 테스트

```sh
python manage.py test
```

조교 권한, 붙여넣은 표 읽기, 이미지 추출 응답 처리, 검수·세션 개설·마감, 복수 응답과 중복 제출, 세션 통계, 학생 시험 기록·단원 누적을 HTTP 요청으로 검증합니다. 한 반의 동시 제출, 중복 요청, 접수 마감과 제출이 겹치는 상황을 검증합니다. 테스트용 PostgreSQL 연결을 `DATABASE_URL`로 지정하면 같은 테스트를 PostgreSQL에서 실행할 수 있습니다. 자동 테스트에서 Gemini 응답은 네트워크 경계에서 대체합니다.

## 무료 배포

1. [Neon 콘솔](https://console.neon.tech/)에서 무료 PostgreSQL 프로젝트를 생성하고 AWS 싱가포르 리전을 선택합니다. **Connect**에서 Direct connection URL을 확인합니다.
2. Render 무료 플랜에서는 Shell을 제공하지 않으므로, 로컬 터미널에서 그 연결 URL을 환경변수로 설정해 초기 관리자 계정을 준비합니다. 아래 첫 명령을 실행하면 URL 입력은 화면에 표시되지 않습니다.

   ```sh
   read -rs DATABASE_URL
   export DATABASE_URL
   python manage.py migrate
   python manage.py setup_assistants
   python manage.py createsuperuser
   unset DATABASE_URL
   ```

3. 변경 사항을 GitHub에 올린 뒤 [Render 대시보드](https://dashboard.render.com/)에서 **New → Blueprint**를 열고 해당 저장소와 브랜치를 선택합니다. `render.yaml`은 싱가포르 무료 웹 서비스 한 대를 설정합니다. Render의 `DATABASE_URL`에 Neon 연결 URL을 입력합니다. 자동 추출을 쓸 경우 운영용 `GEMINI_API_KEY`를 Render의 서비스 환경변수로 추가합니다.
4. 배포된 주소에서 조교 계정 또는 초기 관리자 계정으로 로그인합니다. 테스트용 반과 시험을 열어 학생 링크 제출과 조교 통계를 확인합니다.

학생·시험 데이터는 Neon에 저장됩니다. Render 무료 서버는 15분간 요청이 없으면 대기 상태에 들어가며, 다음 접속에서 서버 기동에 약 1분이 걸릴 수 있습니다.

DB 사본이 필요하면 PostgreSQL 클라이언트의 `pg_dump`로 백업하고, 복원은 별도 테스트 DB에서 먼저 확인합니다. 로컬 SQLite 파일은 `python manage.py backup_grading <출력경로>` 명령으로 백업할 수 있습니다.
