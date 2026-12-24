# 📦 s21-github-watcher (Termux 3호)

## ⚡ 빠른 시작 (Termux)

- **권장 Termux 설치**: F-Droid — https://f-droid.org/packages/com.termux/ (`Version 0.118.3` 권장, Play 스토어판은 삭제 후 설치)
- **배터리 설정**: `배터리 보호 → 최대(80%)`, `Termux`·`까비리모트` 모두 `배터리 → 제한 없음`
- **초기 세팅 한 줄** (Termux 앱에서 그대로 복사·붙여넣기):

```bash
pkg update -y && pkg upgrade -y && pkg install -y python unzip curl cronie && termux-setup-storage && termux-wake-lock
```

- **실기기 기준 메모**: `Android 14 / One UI 6.1` (`dataSync` 6시간 제한 비적용)
- **보안 유지**: 실제 토큰 0개 (토큰은 S21 로컬 `.env`에만 두고 커밋·공유 금지), `WORKER_TRIGGER_ENABLED=false` 기본 유지

> 자세한 설치·설정·실행 방법은 아래 1절부터 이어집니다.

갤럭시 S21 **Termux**에서 공유 GitHub 저장소 7곳의 **PR / CI / 새 커밋** 변화를 감시하고, **변화가 있을 때만** 텔레그램으로 알리는 단독 키트입니다.
Python 표준 라이브러리만 쓰므로 Termux에서 `pip install` 없이 바로 실행됩니다. (Pickle 토큰 0원 목표)

- 화면 OFF 상태에서 `python` 단일 루프 또는 `cron --once`로 동작
- 저장소 목록·간격·상한은 전부 `config.json`에서 읽음 (코드 하드코딩 없음, 7개 이상 쉽게 추가)
- 로그에 `GITHUB_TOKEN` · `TELEGRAM_BOT_TOKEN` · `Authorization` 값을 절대 출력하지 않음
- 실제 S21 설치·cron 등록은 이 키트 범위 밖입니다. (설치 가이드만 포함)

## 구성 파일

| 파일 | 역할 |
|---|---|
| `watch_github.py` | 메인 감시 스크립트 (표준 라이브러리만 사용) |
| `worker_trigger.py` | Termux → `kkabi-remote-web` Worker HMAC 서명 요청 헬퍼 (**기본 비활성**) |
| `config.example.json` | 저장소 7곳 + 감시 설정 템플릿 → `cp` 해서 `config.json`으로 사용 |
| `.env.example` | 토큰 플레이스홀더 → `cp` 해서 `.env`로 사용 (`chmod 600 .env`) |
| `.gitignore` | `.env` · `state.json` · 로그가 실수로 커밋되지 않게 함 |
| `test_watch_github.py` | 완전 오프라인 mock HTTP 단위 테스트 (`unittest`) |
| `README.md` | 이 문서 |

## 1. Termux 준비 (F-Droid)

1. **F-Droid**에서 Termux 설치 (Play Store 버전은 구버전이라 쓰지 않습니다).
2. 패키지 설치:
   ```bash
   pkg update && pkg upgrade
   pkg install python unzip nano termux-api
   # cron 을 쓸 경우에만:
   pkg install cron
   ```
3. 키트 풀기:
   ```bash
   cd ~
   unzip ~/storage/downloads/s21-github-watcher.zip
   cd ~/s21-github-watcher
   ```
4. 설정 파일 만들기:
   ```bash
   cp config.example.json config.json
   cp .env.example .env
   chmod 600 .env
   nano .env
   ```
   `.env`에 `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`를 채웁니다.
   (`WORKER_TRIGGER_*`는 아래 7절 참고 — 기본은 `false` 그대로 둡니다.)

### GitHub Token (최소 권한)

- **Fine-grained PAT**, Repository access: **Only select repositories** → 공유 저장소 7곳만.
- Permissions: **Contents Read-only**, **Pull requests Read-only**, **Actions Read-only**
  (Metadata Read-only는 자동 포함).
- 토큰은 `.env`(권한 600) 또는 환경변수에만 둡니다. APK/스크립트/채팅에 넣지 않습니다.

### 텔레그램

- BotFather에서 받은 `TELEGRAM_BOT_TOKEN`과 알림을 받을 `TELEGRAM_CHAT_ID`(예: `@aiofficer_bot` 대화방)를 `.env`에 넣습니다.

## 2. 첫 기준선 저장 → 미리보기 → 실행

```bash
cd ~/s21-github-watcher
python watch_github.py --init-baseline --dry-run   # 현재 상태를 기준선(state.json)으로만 저장, 알림 0건
python watch_github.py --once --dry-run            # 1회 점검 미리보기 (텔레그램 발송 없음, state 변경 없음)
python watch_github.py --once                      # 1회 실제 점검 (변화가 있으면 텔레그램 발송)
```

- `--init-baseline`은 `--dry-run`과 함께 써도 **기준선 `state.json`을 저장**합니다(알림 0건).
- 기준선이 없는 저장소는 첫 점검 때 자동으로 조용히 기준선만 잡습니다(스팸 방지).
- `--dry-run`은 텔레그램을 실제로 보내지 않고 `[DRY-RUN]` 본문만 출력하며 `state.json`을 바꾸지 않습니다.
- 변화가 없으면 stdout에 요약 **1줄**만 남기고 텔레그램 알림은 0건입니다.

## 3. 백그라운드 실행 (둘 중 하나)

### 방법 A — `nohup` + `termux-wake-lock` (권장: 화면 OFF에서도 주기 정확)

```bash
termux-wake-lock
nohup python watch_github.py >> watcher.log 2>&1 &
# 중지: pkill -f watch_github.py && termux-wake-unlock
```

- `config.json`의 `poll_seconds`(기본 120초)마다 한 번씩 점검합니다.
- `termux-wake-lock`은 Termux 알림창에 상주합니다. 필요할 때만 쓰고, 작업이 끝나면 `termux-wake-unlock`.

### 방법 B — `cron` (`--once` 모드)

```bash
pkg install cron
crond        # 또는 termux-services 사용 시: sv-enable crond && sv up crond
crontab -e
```

```cron
*/2 * * * * cd ~/s21-github-watcher && python watch_github.py --once >> cron.log 2>&1
```

- Android 딥 슬립에서 cron이 늦어질 수 있으므로, 반응 속도가 중요하면 방법 A(루프 + wake-lock)를 권장합니다.
- cron과 `nohup` 루프를 **동시에 켜지 마세요** (중복 실행 방지).

### 배터리 / 절전 설정 (S21)

1. 설정 → 배터리 → **배터리 보호 최대 80%**
2. 설정 → 앱 → Termux → 배터리 → **제한 없음**
3. 설정 → 배터리 → **딥 슬립(절전) 앱 목록에서 Termux 제외**
4. Termux 안에서 `termux-wake-lock`
5. Termux는 **화면·접근성에 무접촉** — 화면 캡처/터치/접근성 서비스를 쓰지 않습니다 (까비리모트 WebView 상태와 분리).

## 4. 감시 항목과 동작 규칙

매 점검마다 저장소마다 아래 3개 API를 호출합니다.

| 항목 | API | 알림 조건 |
|---|---|---|
| 기본 브랜치 최신 커밋 | `GET /repos/{owner}/{repo}/commits/{branch}?per_page=1` | 기준선 대비 SHA가 바뀔 때 (`NEW COMMIT`) |
| PR 상태 | `GET /repos/{owner}/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=10` | 생성(`PR OPENED`) / 업데이트(`PR UPDATED`) / 병합(`PR MERGED`) / 닫힘(`PR CLOSED`) |
| CI workflow runs | `GET /repos/{owner}/{repo}/actions/runs?per_page=5` | `completed` + `success`/`failure`/`cancelled` 등 결론이 새로 바뀔 때 (`CI SUCCESS` / `CI FAILED` / `CI CANCELLED`) |

- 진행 중(`in_progress`/`queued`)인 CI는 알림하지 않고, `completed`가 된 시점에만 알립니다.
- **무음 원칙**: 변화가 없으면 알림 0건, stdout 요약 1줄만 출력.
- **중복 방지/쿨다운**: 같은 이벤트 키(`repo:kind:id:state`, 예: `narcionv-dev/kkabi-office:pr:21:merged`)는 `dedupe_ttl_seconds`(기본 600초) 안에 다시 보내지 않습니다.
- **폭주 방지**: 한 실행에서 보내는 알림은 `max_alerts_per_run`(기본 8건)까지. 초과분은 `suppressed` 로그만 남기고 상태는 갱신합니다.
- **오류 격리**: 한 저장소에서 HTTP/네트워크 오류가 나도 나머지 저장소 점검은 계속합니다.
- **Rate limit**: `X-RateLimit-Remaining`이 `rate_limit_warn_threshold`(기본 50) 미만이면 경고 로그, HTTP 403/429는 `Retry-After`/지수 backoff로 `max_retries`번 재시도합니다.
- state 저장은 **atomic write**: 같은 폴더 임시 파일에 쓰고 `os.replace`로 교체합니다. 저장소별로 `last_commit`, `last_pr_state`, `last_workflow_state`, `last_sent_keys`를 보관합니다.

## 5. 알림 포맷

```
[kkabi-remote-web]
PR MERGED
#21 기기 내 Pause 기능 추가
Merge commit: deadbee
https://github.com/narcionv-dev/kkabi-remote-web/pull/21
```

```
[kkabi-remote-web]
CI FAILED
Workflow: Android CI
Commit: 4f3f47d
Branch: main
시간: 20:15 KST
https://github.com/narcionv-dev/kkabi-remote-web/actions/runs/101
```

```
[kkabi-remote-web]
NEW COMMIT
bbbbbbb fix: pause guard
Branch: main
https://github.com/narcionv-dev/kkabi-remote-web/commit/bbbbbbbb...
```

```
[kkabi-remote-web]
PR UPDATED
#21 기기 내 Pause 기능 추가
State: OPEN
Commit: 2222222
https://github.com/narcionv-dev/kkabi-remote-web/pull/21
```

## 6. `config.json` 옵션

| 키 | 기본값 | 설명 |
|---|---|---|
| `repos` | 7개 저장소 | `"owner/name"` 문자열 또는 `{"repo": "owner/name", "branch": "main"}`. `{"owner": "...", "repo": "..."}` 형식도 지원 |
| `default_branch` | `"main"` | 저장소별 `branch`가 없을 때 사용 |
| `poll_seconds` | `120` | 루프 모드 점검 간격(초) |
| `dedupe_ttl_seconds` | `600` | 같은 이벤트 키 재발송 차단 시간(초) |
| `max_alerts_per_run` | `8` | 한 실행당 최대 알림 수 (0이면 무제한) |
| `allowed_worker_commands` | `["open","state","screenshot"]` | `worker_trigger.py`가 쓸 수 있는 명령 부분집합(화이트리스트와 교집합으로만 좁힘) |
| `request_timeout_seconds` | `15` | HTTP 타임아웃 |
| `rate_limit_warn_threshold` | `50` | 남은 GitHub 호출 수 경고 기준 |
| `max_retries` | `2` | 403/429 backoff 재시도 횟수 |
| `backoff_base_seconds` | `1.0` | 지수 backoff 기본값(초) |
| `github_api_base` / `telegram_api_base` | 공식 URL | 테스트/프록시용 |

다른 브랜치를 감시하려면:
```json
"repos": [
  "narcionv-dev/kkabi-remote-web",
  {"repo": "narcionv-dev/kkabi-office", "branch": "develop"}
]
```

## 7. Termux → Worker 서명 요청 (`worker_trigger.py`, 기본 비활성)

지시서 §10~13의 최소 보안 스펙을 구현한 **선택 모듈**입니다. `.env`에 `WORKER_TRIGGER_ENABLED=false`가 기본이며, 이 상태에서는 어떤 요청도 보내지 않습니다.

- 허용 명령 화이트리스트: **`open` · `state` · `screenshot`** 뿐. `eval`, `shell`, `upload_file` 등은 호출 즉시 `ValueError`로 거부합니다. (`config.json`의 `allowed_worker_commands`는 이 화이트리스트를 **좁힐 수만** 있습니다.)
- 페이로드: `{"device_id": "s21-01", "command": "state", "timestamp": 1790000000, "nonce": "...", "request_id": "<uuid>"}`
- 서명: `X-Signature: sha256=<HMAC-SHA256(secret, method + path + timestamp + nonce + body)>`
- `nonce`와 `request_id`는 요청마다 새로 생성합니다(고유성 보장).
- 요청 실패 예외 메시지에도 비밀값을 남기지 않습니다.

켜는 법(Worker 측 서명 검증 엔드포인트가 배포된 뒤에만):
```bash
# .env
WORKER_TRIGGER_ENABLED=true
WORKER_BASE_URL=https://<worker>.workers.dev
WORKER_TRIGGER_SECRET=<Worker와 같은 HMAC 비밀값>
WORKER_DEVICE_ID=s21-01
```
```bash
python worker_trigger.py --command state
python worker_trigger.py --command screenshot --path /command --config config.json
# 다른 명령은 즉시 거부됨 (exit 2): python worker_trigger.py --command eval
```
> ⚠️ 현재 `kkabi-remote-web` Worker의 `/cmd`는 `{cmd, args, id}` 형식이며 이 HMAC 서명을 검증하지 않습니다. Worker에 서명 검증 엔드포인트(기본 경로 `/command`)가 추가되기 전까지는 `WORKER_TRIGGER_ENABLED=false`로 두세요. 경로가 다르면 `--path`로 맞춥니다.

## 8. 보안 체크리스트

- [ ] GitHub Token은 **fine-grained read-only**, 공유 7개 저장소만 (Contents / Pull requests / Actions Read).
- [ ] `.env`는 S21 로컬에만(`chmod 600 .env`), **GitHub·채팅·압축파일에 올리지 않음** (`.gitignore` 포함, zip에서도 제외).
- [ ] 로그에 토큰/`Authorization` 값이 찍히지 않음 (내장 `Redactor`가 마스킹, 텔레그램 오류도 URL 미출력).
- [ ] Termux는 **화면·접근성 무접촉** (캡처/터치/접근성 서비스 없음).
- [ ] 배터리 보호 **최대 80%** + Termux **딥 슬립 제외** + **배터리 제한 없음** + **`termux-wake-lock`**.
- [ ] 텔레그램 봇은 알림 전용 대화방으로만 사용.
- [ ] `state.json`에는 토큰이 저장되지 않음(커밋 SHA, PR 메타데이터, 이벤트 키만).

## 9. 테스트 (오프라인, 실제 API 호출 없음)

```bash
cd ~/s21-github-watcher
python -m unittest discover -s . -v
```
워크스페이스에서 한 번에 돌릴 때:
```bash
python3 -m unittest discover -s tools/s21-github-watcher -v
```
테스트는 mock HTTP transport만 사용하며 실제 GitHub/텔레그램에 접속하지 않습니다.

## 10. 상태 초기화 / 문제 해결

- 기준선을 다시 잡고 싶으면: `python watch_github.py --init-baseline --dry-run` (또는 `rm state.json`).
- `--dry-run`으로 먼저 확인하고, 실제 발송은 `--once`로 확인합니다.
- `config.json`을 고친 뒤에는 루프(nohup) 프로세스를 재시작해야 반영됩니다.
- 텔레그램이 안 오면: `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` 값, 봇과의 대화방 시작 여부, `python watch_github.py --once --dry-run`의 `[DRY-RUN]` 출력을 확인합니다.
