# s21-worker — 갤럭시 S21(Termux) 통합 워커

공기계 **갤럭시 S21 Termux**에서 돌아가는 통합 감시·제어 워커입니다.
기존 3호 `s21-github-watcher` 와 2호 `s21-ddalkak-watcher` 를 하나의 모듈 플랫폼으로
합치고, Notion 감시 · 라이브 사이트 상태 점검 · 공유 제어판 명령 · 텔레그램 2-way 명령 ·
안전 자동 업데이트 · 선택 AI 브리지를 더했습니다.

- **Python 표준 라이브러리만 사용** (`pip install` 불필요, Termux `pkg install python` 만)
- **하드코딩된 비밀값 없음** — 토큰은 `.env`/환경변수에서만 읽고 로그에 남기지 않음
- **`WORKER_TRIGGER_ENABLED=false` 유지** — SSH·임의 shell 실행 기능 없음
- 이 폴더 파일만으로 자체 완결 (다른 폴더 import 없음)

> ⚠️ 이 폴더는 `app/`, `worker/`, `contracts/`, `.github/workflows/`, `AI/`,
> `tools/s21-github-watcher/` 를 전혀 수정하지 않고 `tools/s21-worker/` 만 추가합니다.

---

## 1. 빠른 시작 (Termux)

```bash
cd ~/storage/downloads
mkdir -p s21-worker && cd s21-worker
# 이 폴더의 파일을 복사/압축 해제한 뒤
cp config.example.json config.json
cp .env.example .env && chmod 600 .env
nano .env            # GITHUB_TOKEN · TELEGRAM_BOT_TOKEN · TELEGRAM_CHAT_ID 입력

python3 -m unittest discover -v     # 전체 테스트 (오프라인)
python3 worker.py --status          # 현재 상태
python3 worker.py --once            # 1회 실행 (cron/supervisor 용)
python3 worker.py                   # 상시 실행
```

`.env` 핵심 키:

| 키 | 설명 |
|---|---|
| `GITHUB_TOKEN` | fine-grained PAT(read-only: Contents / Pull requests / Actions). 있으면 `github_watcher` 기본 활성 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | 알림 발송 + 2-way 명령. **이 chat_id 하나만 허용** |
| `NOTION_TOKEN` | `notion_watcher`·핸드오프용 (기본 비활성) |
| `LLM_API_KEY` | 비어 있으면 AI 브리지 완전 비활성 |
| `HANDOFF_ENABLED` | 기본 `false` |
| `WORKER_TRIGGER_ENABLED` | **항상 `false` 유지** |

종료 코드 (supervisor 호환): `0` 정상 / `1` 런타임 오류 / `2` 설정 오류 /
`75` 자동 업데이트 적용됨 → 재시작 필요.

---

## 2. 구조

| 파일 | 역할 |
|---|---|
| `worker.py` | 메인 루프: 활성 모듈 스케줄 실행, `commands.json` 처리, 텔레그램 명령 폴링, 선택 자동 업데이트, atomic 상태 저장 |
| `modules/base.py` | 공통 모듈 인터페이스: `check(config, state) -> (alerts, new_state)`, `ModuleMetadata(name, default_interval_seconds, enabled_by_default)` |
| `modules/formatting.py` | PR-T3 공통 helper — 2줄 고정 포맷(`two_line_alert`), 코드포인트/UTF-16 안전 절단(ZWJ·조합문자·국기 쌍 경계 보존), 비밀값 마스킹(`SecretRedactor` 재사용), `stable_state_hash`·`alerts_hash`, TTL/상한 캐시 정리(`prune_cache`) |
| `modules/github_watcher.py` | GitHub PR/CI/커밋 감시 (독립형, `GITHUB_TOKEN` 있을 때 기본 활성). 403/429 backoff 대기는 실제 `sleep_fn`(기본 `time.sleep`, 주입 가능·상한 `max_backoff_seconds` 기본 30초) 사용 |
| `modules/ddalkak_watcher.py` | 공식 `https://ddalkak.work/events.json` 감시, `requires.*` 5종 필터, `exclude_expired`, retry-safe `seen_ids` (기본 활성) |
| `modules/notion_watcher.py` | Notion 페이지/댓글 읽기 전용 감시 (**기본 비활성**, `NOTION_TOKEN`+`page_ids` 설정 시 활성) — 1호 `s21-notion-watcher` 자리 |
| `modules/site_health.py` | 라이브 URL(option-pro·kkabi-office·rx-receipt·contact) HTTPS 상태 코드·지연·연속 실패 알림 (기본 활성, SSRF 가드) |
| `modules/web_qa.py` | **정적 웹 QA (기본 비활성, 0토큰)** — 페이지 GET · 같은 allow_hosts 의 `href`/`src` HEAD 점검(405/403 시 소량 GET 폴백) · 과대 이미지(`Content-Length` > `max_image_bytes`, 기본 1.5MB) · `forbidden_patterns`(보이는 텍스트 노드만, `<script>`·`<style>`·주석·속성 제외) · 안정 `dedupe_key` · compact 2줄 |
| `security.py` | `SecretRedactor`, SSRF 가드(HTTPS/allow_hosts/IP·사설망 차단/DNS/리다이렉트 매 홉 검증), 안전 HTTP 전송 |
| `auto_update.py` | 하드닝 자동 업데이트 (기본 비활성, `ref` 항상 필수, 다운그레이드 차단, 1시간 쿨다운, SHA-256, zip `VERSION` 대조, 스테이징 테스트, 원자적 교체·롤백) |
| `remote_config.py` | 원격 스위치 — 공개 HTTPS `remote-config.json` 에서 **허용 키 화이트리스트만** 검증·적용 (기본 비활성, `allow_hosts` + SSRF 가드, 금지 키는 문서 전체 거부). v2.1.1: `remote-config.sig` RSA(PKCS#1 v1.5/SHA-256, 표준 라이브러리) 서명 검증 hook — 미설정 시 기존 검증만으로 fallback |
| `command_runner.py` | 공유 제어판 허용 명령 실행기 (화이트리스트 + idempotent 처리 기록) |
| `telegram_bot.py` | 선택적 텔레그램 long-polling 2-way 명령 (`/status` `/digest` `/ddalkak` `/check` `/pause` `/resume` `/ask` `/handoff` `/toggle` `/setkey` `/task`). `poll_timeout_seconds` 를 getUpdates 에 전달(0~50초 클램프) |
| `llm_client.py` | 선택 AI 브리지 — OpenAI 호환 / Gemini REST (키 없으면 비활성). v2.1.1: `complete_with_task(task, …)` — `ask`(6000자/300토큰)·`coding`(12000자/1500토큰) budget + 반복 질문 TTL 캐시(기본 900초·200건, 민감 프롬프트 비캐시). Groq 무료 폴백(옵트인): 429·5xx·timeout/네트워크·invalid JSON·빈 응답 에서만 즉시 전환(`llm.fallback.groq.enabled=true` + `GROQ_API_KEY`). OpenRouter `:free` 3단 폴백(키 옵트인): `OPENROUTER_API_KEY` 가 있을 때만 Groq 다음 순서로 1회 시도, `:free` 가 아닌 모델은 fail-closed 거부 |
| `ai_handoff.py` | 선택 `[S21일꾼]` 핸드오프 포스터 — Notion 댓글 / GitHub 이슈·PR 댓글 (기본 비활성). `worker.py` 의 `post_handoff` 경로(텔레그램 `/handoff`, commands.json `handoff`)로만 호출 |
| `storage.py` | `.env` 파싱, 원자적 JSON 상태 저장(`tmp` → `fsync` → `os.replace`) |
| `setkey.py` | 텔레그램 `/setkey` 용 `.env` 원자적 갱신(임시 파일 `O_EXCL`·`0o600` → `chmod` → `fsync` → `os.replace`, 백업 `.env.bak` 도 `0o600`, `LLM_PROVIDER`·`LLM_MODEL`·`LLM_API_KEY` 만 수정, 나머지 줄 원문 보존). v2.1.1: `mask_key`(`****ABCD`)·`/setkey status`·시작 시 `.env` 권한 검사/자동 0600 |
| `modules/mini_coder.py` | 미니 코더 모드 — 텔레그램 `/task <repo_alias> <지시문>` (기본 비활성·opt-in). LLM JSON 계획의 정확 문자열 치환만 적용 → **최종 DIFF 보안 게이트(secret·위험코드·외부 URL·변경량)** → 하드코딩 테스트 게이트 → **2차 스캔** → 새 브랜치 → Draft PR 만. 자기 수정(worker·telegram_bot·mini_coder) 차단·출력 256KB 상한·실패 시 원복+브랜치 정리. `self_improve.enabled=true` 옵트인 시 1단계 자기개선(repo-map·lessons·자율 수정 루프) |
| `modules/repo_map.py` | 1단계 MVP — `ast` 시그니처 목차(파일당 40줄 상한) + 수정 대상 ±30줄 슬라이스. `ast.parse` 실패 시 정규식 `def/class` 폴백, 비-Python 헤더 정규식 지원. 입력 50%+ 절감 |
| `modules/lessons.py` | 1단계 MVP — `state/lessons.jsonl` 오답노트(태그 정확 일치 최대 3건만 주입 · 200건 FIFO · `SecretRedactor` 필수 · `.tmp→os.replace` 원자적 쓰기) |
| `run_watchdog.py` | worker 감시기 — 종료 시 5초 뒤 재시작, 연속 실패 3회 시 중지 + 텔레그램 알림(`⚠️ S21 Worker stopped repeatedly.`) |
| `config.example.json` / `.env.example` / `manifest.example.json` / `commands.example.json` / `remote-config.example.json` | 예시 설정 |
| `test_*.py` | 오프라인 `unittest` 모음 |

### 모듈 활성화 규칙

- `config.json` → `modules.<name>.enabled` 가 있으면 그 값, 없으면 `enabled_by_default`.
- 필수 환경변수가 없으면 활성화되지 않음 (`github_watcher`: `GITHUB_TOKEN`, `notion_watcher`: `NOTION_TOKEN` + `page_ids` + 명시적 `enabled:true`).
- 주기는 `modules.<name>.interval_seconds` 이며, 제어판 `set_interval` 이 상태의 덮어쓰기 값을 설정합니다.

---

## 3. 보안 가드레일

까비 2026-12-25 04:19 검수 요구 3종을 모두 포함합니다.

1. **비밀값 가리기 (`SecretRedactor`)** — 토큰(`ghp_…`, `github_pat_…`, 텔레그램 `bot…`),
   `Authorization`/`Bearer`, API 키(`sk-…`, `AIza…`, `secret_…`)를 모든 로그·오류 메시지에서 `***` 로 치환.
2. **SSRF 가드** (`security.py`, `check_url`·`site_health`·`ddalkak`·자동 업데이트 공통)
   - HTTPS 만 허용, userinfo(`@`)·비기본 포트 금지
   - IP 리터럴, `localhost`, `*.local/.internal/.home.arpa`, 사설/루프백/링크로컬/예약/멀티캐스트 IP 차단
   - 호스트를 **DNS 해석한 모든 주소**가 공용 인터넷인지 확인 (DNS 리바인딩 방지)
   - `allow_hosts` 엄격 검사 (빈 목록 = 전부 거부, `*` 금지)
   - 리다이렉트는 직접 따라가며 **매 홉 재검증 (최대 3회)**
3. **하드닝 `auto_update.py`**
   - `enabled: false` 기본값
   - 매니페스트 `ref`(릴리스 태그 또는 7~40자 커밋 SHA)는 **항상 필수**이며 형식 검증 + `zip_url` 경로에 그 ref 가 실제로 들어있는지 확인. `pinned_ref` 를 설정하면 `manifest.ref` 와 정확히 일치해야 함
   - **zip 내부 `VERSION` 대조** — zip 루트 또는 단일 최상위 폴더에 `VERSION` 파일이 있으면 앞뒤 공백을 제거한 값이 `manifest.version` 과 정확히 같아야 함(불일치는 적용 전 `version_mismatch` 거부 + 1시간 쿨다운). `VERSION` 파일이 없는 기존(legacy) zip 은 호환을 위해 허용
   - **버전 다운그레이드 차단** — 원격 버전 < 현재 버전이면 `force:true` 여도 `downgrade_blocked`
   - **1시간 재시도 쿨다운** — 업그레이드 실패·롤백·스테이징 테스트 실패·VERSION 불일치 후 `rollback_cooldown_seconds: 3600` 동안 재시도 안 함 (`auto_update_state.json` 에 기록)
   - HTTPS allowlist + 정확한 SHA-256 일치 + 임시 폴더 `unittest` 통과 + 원자적 교체/롤백
   - `.env`, `config.json`, `state.json`, `auto_update_state.json`, `commands.json` 은 zip 에 들어 있어도 절대 덮어쓰지 않음
   - 스테이징 테스트에는 비밀 환경변수를 제거하고 넘김
4. **GitHub backoff 대기** — `github_watcher` 의 403/429 재시도 backoff 는 no-op 이 아니라 실제 `sleep_fn`(기본 `time.sleep`, 생성자 주입 가능)으로 대기하며 `max_backoff_seconds`(기본 30초, 상한 60초)로 제한됨. 단위 테스트는 가짜 sleep 을 주입해 즉시 종료
5. **텔레그램 long polling** — `telegram_commands.poll_timeout_seconds`(기본 25초)를 `getUpdates` 의 `timeout` 로 전달하며 0~50초로 클램프. `0` 이면 long polling 없이 매 루프마다 확인
- SSH 없음, 임의 shell 실행 없음, `WORKER_TRIGGER_ENABLED=false` 유지.
- 알림·조회 외에 외부로 개인정보를 보내지 않음 (딸깍 응모 폼 제출 없음 — 알림만).

---

## 4. 공유 제어판 — 까바·까비 모두 지시 가능

두 피클 모두 `narcionv-dev/kkabi-remote-web` 저장소를 통해 업데이트/명령을 올릴 수 있습니다.
워커는 같은 폴더의 `commands.json`(config `commands.commands_file`)을 읽습니다.

```json
{
  "commands": [
    {"id": "2026-12-25-001", "command": "digest", "args": {"module": "ddalkak_watcher"}},
    {"id": "2026-12-25-002", "command": "check_url", "args": {"url": "https://narcion-spec.github.io/option-pro/"}}
  ]
}
```

허용 명령 **ONLY** (`command_runner.py`):

| 명령 | 인자 | 동작 |
|---|---|---|
| `digest` | `{}` 또는 `{"module": "ddalkak_watcher"\|"all"}` | 현재 조건 충족 이벤트 요약 전송 |
| `check_url` | `{"url": "https://…"}` | SSRF 가드 통과한 URL 상태·지연 확인 |
| `pause` | `{}` 또는 `{"minutes": 1..1440}` | 모듈 실행 일시정지 |
| `resume` | `{}` | 일시정지 해제 |
| `set_interval` | `{"module": "…", "seconds": 10..86400}` | 모듈 주기 변경 |
| `self_update` | `{}` 또는 `{"dry_run": true, "force": false}` | 안전 자동 업데이트 1회 확인 |
| `run_module` | `{"module": "…"}` | 해당 모듈 즉시 1회 실행 |
| `ask_llm` | `{"prompt": "…"}` | (선택 AI 브리지) `LLM_API_KEY` 가 있을 때만 LLM 호출. 없으면 비활성 응답만 돌려주고 네트워크 호출 없음 |
| `handoff` | `{"text": "…", "key": "…"}` | (선택 핸드오프) `HANDOFF_ENABLED=true` 와 대상·토큰이 있을 때만 게시. 없으면 비활성 응답만 |

- 화이트리스트 외 명령·알 수 없는 인자·타입 오류는 실행하지 않고 `rejected` 로 기록.
- 명령 `id` 를 `state.json → processed_commands` 에 기록해 같은 ID 는 두 번 실행하지 않음 (idempotent).
- `commands.example.json` 을 복사해 쓰고, 실제 `commands.json` 은 로컬에 둡니다.

### 업데이트 배포 방법 (까바·까비 공통)

1. `tools/s21-worker/` 변경 후 테스트 통과 확인.
2. 릴리스 태그(예 `v2.0.1`)를 만들고 `dist/s21-worker.zip` 배포.
3. `manifest.json` 의 `version`, `ref`, `zip_url`, `sha256` 갱신 (`ref` 는 항상 필수 — 태그 또는 커밋 SHA, `zip_url` 경로에 같은 ref 포함). 배포 zip 에 `VERSION` 파일을 넣는다면 앞뒤 공백을 제거한 값이 `manifest.version` 과 정확히 같아야 함
4. 워커 config 의 `auto_update.enabled` 를 `true`, `manifest_url` 을 매니페스트 URL 로 설정.
5. 워커가 주기적으로 확인 → SHA-256 → 스테이징 테스트 → 교체 → `exit 75` 로 supervisor 재시작.

`manifest.example.json` 참고:
```json
{
  "version": "2.0.0",
  "ref": "v2.0.0",
  "zip_url": "https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/v2.0.0/dist/s21-worker.zip",
  "sha256": "<64 hex>",
  "min_python": "3.8"
}
```

---

## 5. 텔레그램 2-way 명령

`TELEGRAM_BOT_TOKEN`·`TELEGRAM_CHAT_ID` 가 있고 `telegram_commands.enabled`(기본 true) 일 때만 동작.
**`TELEGRAM_CHAT_ID` 의 채팅에서 온 메시지에만 반응**하며 다른 chat_id 는 조용히 무시합니다.

| 명령 | 동작 |
|---|---|
| `/status` | 워커·모듈 상태 요약 — `status_metrics` 모듈이 있으면 끝에 `📊 S21 지표 위젯 — ...` 진단 1줄(relay_url 출처·token 설정됨/미설정·마지막 전송 OK/실패 코드, URL·토큰 원문 없음)을 붙인다 |
| `/digest` | 딸깍 이벤트 요약 전송 |
| `/ddalkak` | 딸깍 이벤트 요약 전송 |
| `/check <url>` | SSRF 가드 통과한 URL 상태·지연 확인 |
| `/pause [분]` | 모듈 일시정지 |
| `/resume` | 일시정지 해제 |
| `/ask <질문>` | (선택 AI 브리지) `LLM_API_KEY` 가 있을 때만 LLM 호출. 없으면 비활성 안내 |
| `/handoff <메시지>` | (선택 핸드오프) `HANDOFF_ENABLED=true` + 대상·토큰이 있을 때만 게시. 없으면 비활성 안내 |
| `/toggle <module> on|off` | 허용된 모듈의 `enabled` 즉시 켜기/끄기 (`state.json → module_toggles`, 재시작에도 유지) |
| `/flag` · `/flag list` · `/flag <key> on|off` · `/flag mini_coder.max_tasks_per_day 5|20` | 허용된 `TELEGRAM_CHAT_ID` 전용 — allowlist boolean 13종만 조회·변경(`junior_news.html_enabled`·`junior_news.dry_run`·`giveaway_watch.enabled`·`mini_coder.self_improve.enabled`·`issue_queue.enabled`·`mini_coder.allow_ai_office`·`mini_coder.allow_status_widget`·`status_metrics.enabled`·`widget_update.enabled`·`geo_audit.enabled`·`release_watch.enabled`·`ssl_cert_watch.enabled`·`security_scan.enabled`). 임의 키·`auto_merge`·`allowed_repos` 등은 거부 · `config.json` 원자적 저장(0o600) + 즉시 반영 · `state/flag_audit.jsonl` 감사(200건 FIFO) · `/flag` 응답과 `/menu` 의 `🚩 플래그` 버튼에서 13종 1탭 토글 인라인 버튼(현재 상태 on/off/미설정 표시, `callback_data` `flag:<idx>:<on|off>` ≤64바이트 · allowlist 검증 · 기존 `handle_flag` 위임). `issue_queue.enabled` 는 ON 시 IssueQueue 를 fail-closed 로 즉시 초기화(비공개 저장소 확인 유지)·OFF 시 폴링 즉시 중단, 재시작 시 config.json 값 복원 · 별도 allowlist 로 `mini_coder.max_tasks_per_day` 5↔20 1탭 한도 버튼(`flag:lim:<5|20>`, 허용 외 숫자 거부 · `MiniCoder.settings` 즉시 반영) · `mini_coder.allow_ai_office` 1탭 버튼(`🟢 ai-office ON`/`⚪ ai-office OFF`, `flag:5:on|off`)은 ON 시 런타임 `mini_coder.allowed_repos["ai-office"]="narcionv-dev/ai-office"` 만 보강(기존 alias·config.json 원문 유지)하고 OFF 시 그 값만 제거 · `mini_coder.allow_status_widget` 1탭 버튼(`🟢 status-widget ON`/`⚪ status-widget OFF`, `flag:6:on|off`)은 ON 시 런타임 `mini_coder.allowed_repos["status-widget"]="narcionv-dev/kkabi-status-widget-android"` 만 보강(기존 alias·config.json 원문 유지)하고 OFF 시 그 값만 제거 · `status_metrics.enabled` 1탭 버튼(`🟢 상태 위젯 ON`/`⚪ 상태 위젯 OFF`, `flag:7:on|off`)은 기본 false·미설정도 ⚪ OFF 로 표시하고, ON 시 `modules.status_metrics.enabled=true` 를 런타임에 즉시 반영하며 `state.last_run["status_metrics"]` 를 비워 15분 대기 없이 다음 사이클에 첫 `POST /metrics` 가 나가게 한다(재시작 시 config.json 값 복원) · `widget_update.enabled` 1탭 버튼(`🟢 원격 업데이트 ON`/`⚪ 원격 업데이트 OFF`, `flag:8:on|off`)은 기본 false·미설정도 ⚪ OFF 로 표시하고, ON 시 `modules.widget_update.enabled=true` 를 런타임에 즉시 반영하며 `state.last_run["widget_update"]` 를 비워 60초 대기 없이 다음 사이클에 첫 `GET /widget/update-apply/next` 가 나가게 한다(재시작 시 config.json 값 복원) · `geo_audit.enabled` 1탭 버튼(`🟢 GEO 감사 ON`/`⚪ GEO 감사 OFF`, `flag:9:on|off`) · `release_watch.enabled` 1탭 버튼(`🟢 릴리스 감시 ON`/`⚪ 릴리스 감시 OFF`, `flag:10:on|off`) · `ssl_cert_watch.enabled` 1탭 버튼(`🟢 SSL 인증서 감시 ON`/`⚪ SSL 인증서 감시 OFF`, `flag:11:on|off`) · `security_scan.enabled` 1탭 버튼(`🟢 보안 스캔 ON`/`⚪ 보안 스캔 OFF`, `flag:12:on|off`) 은 모두 기본 false·미설정도 ⚪ OFF 로 표시하고, ON 시 `modules.<name>.enabled=true` 를 런타임에 즉시 반영하며 `state.last_run[<name>]` 를 비워 주기(21600s·3600s)를 기다리지 않고 다음 사이클에 지연 로더가 바로 로드·실행한다. config.json 의 대상이 비어 있거나 `example.com` 자리표시자·빈 `root` 여도 런타임에서 실제 기본값(geo_audit 2곳·release_watch 2저장소·ssl_cert_watch 3호스트·security_scan `.`)으로 보완하며 사용자가 직접 넣은 값은 덮어쓰지 않는다(재시작 시 config.json 값 복원) |
| `/junior_answer [YYYY-MM-DD]` | (관리자 `TELEGRAM_CHAT_ID` 전용) 주니어 신문 비공개 정답표(`state.answer_keys`) 조회 — 짧은 부모님용 한국어 메시지 · 날짜 생략 시 오늘(KST), 없으면 가장 최근 보관분 안내 · `modules.junior_news.send_answer_key_telegram`(기본 false)이 true 면 새 정답표를 관리자에게만 별도 직송 |
| `/setkey <provider> <api_key> [model]` · `/setkey off` · `/setkey status` | (허용된 `TELEGRAM_CHAT_ID` 전용) LLM 키를 `.env` 에 원자적 저장(0o600+백업)하고 재시작 없이 즉시 반영 · 원본 메시지 자동 삭제 · `status` 는 `****ABCD` 마스킹된 키 상태만 표시 · 서비스 키 `kakao`·`kakao_memo`·`kakao_memo_refresh`·`openrouter`·`relay`(`RELAY_TOKEN`, 지표 위젯 push)는 해당 줄 하나만 갱신하며, `relay` 는 `worker.env`·`status_metrics` 모듈 env 까지 hot-reload 하고 다음 사이클에 바로 push 한다 |
| `/setrelay <https://...workers.dev>` | (허용된 `TELEGRAM_CHAT_ID` 전용) `.env` 의 `RELAY_URL` 한 줄만 0o600 원자 저장(`.env.bak` 0o600 · 다른 줄 원문 보존) · 끝 `/` 와 정확한 `/metrics` 경로만 정규화로 제거 · `status_metrics.validate_relay_url()` 로 https·`allow_hosts`(기본 `*.workers.dev`)·포트 443·경로/쿼리/userinfo 를 fail-closed 검증(거부 시 `.env` 무변경) · `worker.env`·`status_metrics.env` hot-reload + `last_run["status_metrics"]` 예약을 비워 다음 사이클에 곧바로 `POST /metrics` · 응답 `✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)`, 꺼져 있으면 `/flag` 안내 |
| `/task <repo_alias> <지시문>` · `/task status` | (미니 코더 — 기본 비활성) 허용 저장소의 작은 수정 1건 → 테스트 통과 시 새 브랜치 + Draft PR 만 (§11) |
| `/update` · `/update check` · `/update apply` | (자기 업데이트 — 기본 비활성) `git fetch` → 새 커밋 확인 · `apply` 는 `ff-only pull` → `unittest` → 통과 시 `os.execv` 로 스스로 재시작 (§13) |

- 📎 **`.txt` 첨부 명령**: 허용된 `TELEGRAM_CHAT_ID` 에서 32KB 이하 UTF-8 `.txt` 를 첨부하면 파일 안의 허용 명령을 일반 텍스트 명령과 같은 파서(`ALLOWED_BOT_COMMANDS`)로 실행합니다(캡션 `/task` + 본문 인자 조합 가능, 그 외 파일·초과 용량·경로 이상은 거부).

- ⚠️ `/setkey` 의 키는 텔레그램 대화방에 **평문으로 전송**되므로 원본 메시지 삭제 실패·기기/계정 노출에 주의하고, 노출이 의심되면 발급처에서 키를 바로 폐기·재발급하세요.

- `telegram_commands.poll_timeout_seconds`(기본 25초)는 `getUpdates` long-polling `timeout` 으로 전달되며 **0~50초**로 클램프됩니다. HTTP 타임아웃은 `max(봇 타임아웃 25초, poll timeout + 5초)`입니다.
- `/ask`·`/handoff` 는 허용된 `TELEGRAM_CHAT_ID` 채팅에서 온 메시지에만 반응하며, 기본 비활성 상태에서는 네트워크 호출 없이 “비활성” 안내만 답합니다.

---

## 6. 선택 AI 브리지 활성화 (기본 비활성 · 명시적 opt-in 경로)

두 기능 모두 **기본 비활성**이고, 켜지 않으면 어떤 경로로도 외부 호출을 하지 않습니다.
`worker.py` 는 아래의 명시적 경로를 제공합니다.

| 기능 | 활성 조건 | 호출 경로 |
|---|---|---|
| LLM 브리지 (`llm_client.py`) | `.env` 의 `LLM_API_KEY` 가 비어 있지 않음 | 텔레그램 `/ask <질문>` · `commands.json` `ask_llm {"prompt": "…"}` |
| `[S21일꾼]` 핸드오프 (`ai_handoff.py`) | `.env` `HANDOFF_ENABLED=true` + `NOTION_TOKEN`/`GITHUB_TOKEN` + `config.json → handoff` 대상 | 텔레그램 `/handoff <메시지>` · `commands.json` `handoff {"text": "…", "key": "…"}` |

- 둘 다 꺼져 있을 때 위 명령을 보내면 “비활성” 안내만 답하고 네트워크 호출은 0건입니다.
- `worker.py --status` 의 `AI 브리지(LLM)` · `AI 핸드오프([S21일꾼])` 줄이 실제 활성 상태를 보여 줍니다.
- `handoff` 상태(최근 게시 시각·idempotency key)는 `state.json → handoff` 에 저장됩니다.

### LLM (`llm_client.py`)
`.env` 에 아래를 넣으면 활성화됩니다. `LLM_API_KEY` 가 비어 있으면 완전 비활성(네트워크 호출 없음).

```env
LLM_PROVIDER=openai      # 또는 gemini / openai-compatible
LLM_API_KEY=...
LLM_MODEL=gpt-4o-mini    # 또는 gemini-1.5-flash
LLM_BASE_URL=            # 비우면 기본 엔드포인트
LLM_TIMEOUT_SECONDS=20   # 1..60
LLM_MAX_TOKENS=512       # 최대 2048 상한
# Groq 무료 폴백 (옵트인 · 기본 비활성): config.json llm.fallback.groq.enabled=true 와 함께 설정
GROQ_API_KEY=            # 비우면 폴백 비활성 (유료 크레딧 미사용 · 무료 티어 모델)
GROQ_MODEL=llama-3.3-70b-versatile
GROQ_BASE_URL=           # 비우면 https://api.groq.com/openai/v1
# OpenRouter :free 3단 폴백 (키 옵트인 · 기본 비활성): OPENROUTER_API_KEY 가 있을 때만 켜짐
OPENROUTER_API_KEY=      # 비우면 안전 스킵 (유료 크레딧 미사용 · :free 모델만 허용)
OPENROUTER_MODEL=z-ai/glm-5.3:free   # 반드시 ':free' 로 끝나야 함 — 아니면 fail-closed 거부
OPENROUTER_BASE_URL=     # 비우면 https://openrouter.ai/api/v1
```

무료 폴백 체인은 **Gemini/OpenAI(주) → Groq → OpenRouter `:free`** 입니다. 주 프로바이더가 HTTP 429 · 5xx · timeout/네트워크 오류 · 응답 invalid JSON · 빈 응답으로 실패하면 Groq(사용 가능할 때) → OpenRouter `:free`(키가 있을 때) 순서로 각 1회만 시도합니다(fail-fast, 재시도 없음; 401/400 등 주 프로바이더 4xx 와 보안 가드 거부에는 폴백하지 않음). 폴백 프로바이더의 404(모델 폐기)·429·5xx·timeout 은 즉시 다음 프로바이더로 넘어가고, 모든 폴백이 실패할 때만 오류로 끝납니다. `mini_coder` 는 `parse_llm_plan` JSON 형식 오류 시에만 같은 폴백 체인을 1회 재시도합니다. 키는 환경변수에서만 읽고 `SecretRedactor` 로 가리며, 전환마다 `[llm] fallback provider=… reason=… elapsed_ms=…` 감사 로그 1줄만 남깁니다(키·응답 본문 제외).

활성화되면 허용된 텔레그램 채팅에서 `/ask 질문` 을 보내거나, `commands.json` 에
`{"id": "ai-1", "command": "ask_llm", "args": {"prompt": "질문"}}` 를 넣으면 됩니다.
응답은 텔레그램으로 전송됩니다.

### `[S21일꾼]` 핸드오프 (`ai_handoff.py`)
기본 비활성. 켜려면 `.env` 에 `HANDOFF_ENABLED=true`, `NOTION_TOKEN` 또는 `GITHUB_TOKEN` 을 넣고
`config.json → handoff` 에 대상을 지정합니다.

```json
"handoff": {
  "enabled": true,
  "notion_page_id": "…",
  "github_repo": "narcionv-dev/kkabi-remote-web",
  "github_issue_number": 123,
  "cooldown_seconds": 60
}
```

활성화되면 텔레그램 `/handoff 메시지` 또는 `commands.json` 의 `handoff` 명령으로 게시됩니다.

- 메시지에는 자동으로 `[S21일꾼] ` 접두어가 붙습니다.
- 같은 `idempotency_key` 는 재게시하지 않고, 쿨다운 내 재게시도 막습니다.

---

## 7. 토큰 절약 — PR-T3 (기본값 100% 하위 호환, 전부 opt-in)

`tools/s21-worker` 알림·digest 문구 비대와 `site_health` timestamp dedupe key 문제를 opt-in 으로 줄입니다.
**기본 설정(`format_mode: "default"`, `ai_summary.enabled: false`)은 기존 출력과 100% 동일**합니다.

| 설정 키 | 기본값 | 설명 |
|---|---|---|
| `modules.<name>.format_mode` | `"default"` | `"compact"`(또는 별칭 `"digest_2line"`) → 알림을 정확히 2줄 고정 포맷으로 |
| `alerts.format_mode` | `"default"` | 모듈에 `format_mode` 가 없을 때만 쓰는 전역 기본값(모듈 설정 우선) |
| `alerts.dedupe_enabled` | `true` | worker-level 알림 key dedupe 캐시(`state.dedupe.keys`, TTL+상한) |
| `alerts.dedupe_ttl_seconds` | `86400` | dedupe key TTL |
| `alerts.dedupe_max_keys` | `2000` | dedupe 캐시 최대 항목 수(초과 시 오래된 것부터 제거 — 메모리/디스크 비대화 방지) |
| `alerts.unchanged_suppression` | `true` | 직전 상태 해시가 같고 이미 보낸 같은 알림이면 재발송 0건 |
| `alerts.ai_summary.enabled` | `false` | opt-in AI 1줄 요약(`LLM_API_KEY` 필요). 변경 알림이 **실제로 새로 나갔을 때만** 1회 호출 |
| `modules.ddalkak_watcher.digest_compact_max_items` | `15` | compact digest 상위 표시 건수(0 = 메시지 예산만큼). 나머지는 `… 외 M건` |
| `modules.site_health.dedupe_bucket_seconds` | `3600` | down dedupe_key 의 시간 버킷(초, 최소 60) |

### 7-1. 2줄 고정 포맷 (`format_mode: "compact"` / `"digest_2line"`)

1줄 `[상태] 대상 — 핵심 변화 1줄` / 2줄 `링크 | key=value 요약` — 정확히 2줄(개행 1개)입니다.

```text
[🔔 새 이벤트] 주최자 — 이벤트 e1 신청하고 커피 받아가세요
https://ddalkak.work/events/e1 | 마감=2027-01-20 18:00 (D-5) 경품=커피 기프티콘 ×10명 방식=설문 조건=로그인·인증·캡차·SNS·앱 불필요 대상=누구나 입력=이름,전화번호

[NEW COMMIT] kkabi-remote-web — 1234567 feat: add thing
https://github.com/narcionv-dev/kkabi-remote-web/commit/… | branch=main

[🚨 DOWN] option-pro — 연속 실패 2회 · HTTP 503
https://narcion-spec.github.io/option-pro/ | event=down latency_ms=0.1
```

- 대상 모듈: `ddalkak_watcher` · `github_watcher`(commit/PR/CI) · `site_health`(down/recovered) · `notion_watcher`(page edit/comment).
- 모든 필드는 개행·중복 공백을 1칸으로 접고, 줄별 상한(1줄 160 / 2줄 260 UTF-16 단위)으로 코드포인트 안전 절단합니다
  (한글·영어·日本語·中文·emoji 서로게이트 페어·ZWJ 시퀀스·조합문자·국기 쌍 경계 보존).
- compact 알림·digest 본문은 `SecretRedactor` 로 비밀값을 `***` 로 마스킹한 뒤 절단합니다(마스킹 → 절단 순서).

### 7-2. compact digest (딸깍 30건 → 텔레그램 1메시지)

`format_mode: "compact"` 이면 `/digest`(및 `digest` 명령)가 한 줄 1건 + 유형 묶음 헤더로 압축해
**항상 텔레그램 1메시지(< 4,096 UTF-16 단위)** 로 만듭니다(상위 N건 + `… 외 M건`, 메시지 예산 초과 시 자동 축소).

```text
📋 딸깍 요약 30건/전체 30건 · 2026-12-25 · 마감임박순
유형: 댓글 8 · 퀴즈 8 · 팔로우 7 · 설문 7
1) [배달의민족] 이벤트 01 — … — 2027-01-16 18:00 (D-1) · 치킨 브랜드 1만원권 ×20명 · 댓글 · https://ddalkak.work/events/ev001
…
… 외 15건
```

### 7-3. `site_health` 안정 dedupe key (버그 수정)

- 고침: `site_health:{name}:down:{int(now_ts)}` → `site_health:{name}:down:{bucket}`
  (`bucket = int(now_ts // dedupe_bucket_seconds)`). 현재 시각 원값 대신 시간 버킷을 revision 으로 써서
  같은 down 지속 중 재생성돼도 키가 같습니다.
- 복구 키: `site_health:{name}:recovered:{down_since}` — 해당 장애 에피소드의 시작 시각(`down_since`)을 revision 으로 씀.
- 전이 기반 억제(`down_alerted`)는 그대로: 한 에피소드에서 down 알림 1회, 복구 시 recovered 1회.
- worker-level dedupe 캐시가 같은 키를 TTL(24h) 내 재발송하지 못하게 막습니다(상태가 유실돼도 중복 0).

### 7-4. 변경 없을 때 0건 (unchanged suppression)

- 모듈 상태의 `stable_state_hash`(휘발성 키 `updated_at`·`last_checked_at`·`last_latency_ms`·`last_ok_at` 제외)를
  `state.unchanged.<module>` 에 저장합니다. 직전 해시와 같고 **이미 보낸** 같은 알림 묶음(`alerts_hash`)이면
  텔레그램·알림·(opt-in) AI 요약 호출 모두 0건으로 스킵합니다(미발송 알림은 기존처럼 재시도).
- worker-level dedupe 캐시(`state.dedupe.keys`)는 TTL 만료 + `dedupe_max_keys` 상한(오래된 것부터 제거)으로
  크기를 제한합니다.
- 기존 polling interval(github 120s · ddalkak 1800s · notion 300s · site_health 300s · telegram 25s)은 **변경 없음**.

---

## 8. 정적 웹 QA 모듈 (`modules/web_qa.py` — 기본 비활성 · 0토큰)

고객에게 보여 주는 정적 사이트를 읽기 전용으로 점검합니다. LLM·외부 유료 API 호출 0건,
Python 표준 라이브러리(`html.parser`·`re`·`urllib`)만 사용합니다.
기본값은 **`enabled: false`** 이고, `config.example.json` 의 `modules.web_qa` 가 예시입니다.

- **공개 호스트 한정**: `allow_hosts` 기본값은 `narcion-spec.github.io`, `narcionv-dev.github.io` 두 개뿐입니다.
  모든 요청은 `security.validate_public_url(..., allow_hosts=..., check_dns=True)` / `follow_safe_request` 를 통과해야 하며,
  HTML 페이지 GET 뿐 아니라 `HEAD`/`GET` 자산 점검과 리다이렉트 매 홉도 같은 SSRF 가드를 거칩니다.
- **점검 항목** (target = `name`, `url`, 선택 `forbidden_patterns`, `max_image_bytes`, `check_assets`):
  1. HTML 페이지 GET — 크기 상한 `max_html_bytes`(기본 2MB)·`timeout_seconds`(기본 10초, 상한 60) 제한. HTTP 400+ / 네트워크 오류 / SSRF 차단은 이슈로 보고. `Content-Length` 헤더만으로 상한을 넘거나 스트림 수신 중 상한에 도달하면(본문 0B·`body_truncated` 포함) HTML 파싱을 건너뛰고 `page_too_large` 로 보고합니다.
  2. 페이지 안 `href`/`src` 중 **같은 `allow_hosts`** 의 상대/절대 링크만(중복 제거, `#`·`mailto:`·`javascript:`·외부 호스트·비HTTPS 제외) 최대 `max_links`(기본 20)개를 `HEAD` 로 점검 — 403/405 면 `Range: bytes=0-0` GET 폴백 → 404/5xx 깨진 링크·이미지 탐지.
     GET 폴백은 Range 를 무시하는 `200` 응답에도 실제 본문 수신량을 명확히 제한합니다: `Content-Length` 가 있으면 헤더로 판정하고 본문을 읽지 않으며, 없으면 `max_image_bytes+1` (절대 상한 4MB)까지만 스트림으로 받고 중단합니다(전체 파일을 메모리에 보관하지 않음). `206` 은 `Content-Range` 총량으로 판정합니다.
  3. 이미지(`img src`·`srcset`) 크기(`Content-Length` 또는 `Content-Range` 총량)가 `max_image_bytes`(기본 1,500,000B) 초과 → 과대 이미지 경고.
     **한계**: 이미지 크기 검사는 HTTP 응답 크기 기준이며, 압축(`Content-Encoding: gzip/br` 등) 전송의 경우 디코딩 후 원본 이미지 메모리 크기와 동일하지 않을 수 있습니다(압축 해제 계산 없음).
  4. `forbidden_patterns`(예: 달러 금액 표기 `\$\s*\d`) 는 **HTML 보이는 텍스트 노드에서만** 검사 — `<script>`·`<style>` 내부 코드, HTML 주석, 태그 속성은 제외(JS 템플릿 문자열 `$` 오탐 방지). `&#36;` 같은 charref 는 보이는 `$` 로 디코드됨.
     특수 태그 정책: `title`·`textarea`·`template`·`noscript` 본문은 보이는 본문 텍스트가 아니므로 검사에서 제외하고 내부 참조도 요청하지 않습니다(완전한 브라우저 visibility 구현은 아님).
     **한계**: 실제 브라우저 렌더링(픽셀·computed style·visibility)이 아닌 **정적 HTML text-node 기반 검사**입니다. CSS `content:`·JavaScript 로 생성되는 텍스트·실제 visibility 는 검사하지 않습니다.
  5. **정규식 안전성(ReDoS 방어)**: 표준 `re` 는 timeout 을 걸 수 없어 설정 단계에서 안전한 subset 만 허용합니다 — 길이 200자, 빈 문자열 매치 금지에 더해 **중첩 quantifier**(`(a+)+`, `(a*)*`, `(\d+)*`, `(?:...){2,}`), **quantifier 가 붙은 alternation**(`(a|b)+`), **backreference**(`\1`, `(?P=x)`), 과도한 반복(`{n}` > 100)·quantifier 12개 초과·alternation 8개 초과·그룹 중첩 5단계 초과를 거부합니다.
     같은 프레임(frame) 안의 변폭(unbounded: `*`·`+`·`{m,}`, 가변 `{m,n}`(m != n, n > 1)) atom quantifier 는 **인접**하거나(`.*.*`, `\w+\w+`, `[a-z]+[a-z]+`, `a{0,100}a{0,100}` — 겹칠 수 있는 atom) **3개 이상**이면 거부합니다(`.*.*.*.*.*x`, `.*a.*a.*a.*a.*a.*x` 같은 연속·다수 우회 차단). 괄호·lookaround(`(?=..)`·`(?!..)`·`(?<=..)`·`(?<!..)`) 안에 변폭 quantifier 가 있는 그룹은 부모 프레임에서 변폭 atom 으로 취급해 인접 시(`(?:.*)(?:.*)x`, `(.*)(.*)x`, `(?:a+)(?:a+)x`, `.*(?=.*)x`)와 `(?:ab)+(?:ab)+x` 같은 반복 그룹 인접도 거부합니다. `\$\s*\d`·`\d+\.\d+`·`\bUSD\b`·`\d{2,3}`·`(?:\d+\.\d+)|(?:\d+\.\d+)` 같은 일반 패턴은 그대로 허용되며, 검사 대상 visible text 도 500,000자로 제한됩니다. `|` 분기 안의 변폭 quantifier 는 `branch_max` 로 보존해 그룹 전체를 변폭 그룹으로 판정하므로(`(?:.*|a).*x`, `(?:.*|a)(?:.*|b)x`, `(?:a|.*).*x` 거부) 루트 frame 의 안전한 분기(`a.*|b.*|c.*`)는 그대로 허용됩니다. min=0 선택 quantifier(`?`·`{0,1}`)는 직전 변폭 atom/그룹의 인접 상태를 지우지 않고 통과시켜(`.*a?.*x`, `\\w+a?.*x`, `(?:.*|a)a?.*x` 거부, 직전 변폭 없이 단독인 `a?.*x` 는 허용) 우회를 막습니다.
- **알림·중복 억제**: 문제 집합의 결정적 시그니처로 `web_qa:<name>:issues:<sig>:<bucket>` 키를 만듭니다(시간 버킷은 `dedupe_bucket_seconds`, 기본 3600).
  문제가 그대로면 알림 0건, 발송 성공은 `on_alerts_sent` 로 기록해 미발송 알림은 같은 키로 재시도, 해결되면 `web_qa:<name>:recovered:<issue_since>` 로 복구 알림 1회.
  **ISSUE → RECOVERED → 재발**은 새 issue cycle 로 보고 키에 `:c<cycle>` 을 붙여(첫 cycle 은 기존 형식 유지) 같은 bucket 재발에도 worker-level dedupe 가 새 알림을 막지 않습니다. 상태가 유실돼도 같은 버킷·같은 cycle 이면 키가 같아 중복 발송은 막습니다.
- **`format_mode: "compact"`** → `[🧪 QA ISSUE] 이름 — 문제 N건 · 핵심 1줄` / `URL | issues=.. broken=.. image=.. pattern=.. page=..` 2줄 고정(복구는 `[✅ QA OK]`).
  알림 URL 은 web_qa 가 먼저 정리합니다 — query parameter 이름이 `token`·`access_token`·`auth`·`authorization`·`key`·`api_key`·`apikey`·`secret`·`password`·`credential`·`signature`·`sig`(대소문자 무시) 면 값을 `[REDACTED]***` 로 가리고 fragment 는 제거합니다. **실제 HTTP 요청에는 원본 URL 을 그대로 사용**합니다. 그 밖의 비밀값은 `SecretRedactor` 로 `***` 마스킹합니다.
- **실행**: `python3 worker.py --status` 의 모듈 목록에 `web_qa` 가 표시되고, 켜면 `--once`/`--dry-run --once` 와 제어판 `run_module {"module":"web_qa"}` 로 실행됩니다.

---

## 9. 테스트

```bash
python3 -m py_compile *.py modules/*.py
python3 -m unittest discover -s tools/s21-worker -v
```

오프라인(네트워크 없음)으로 전부 통과합니다. 모듈, SSRF 차단, 버전 다운그레이드 차단,
1시간 롤백 쿨다운, manifest `ref` 필수 검증, zip `VERSION` 대조(일치·불일치·없음),
github_watcher backoff sleep(주입·상한·기본 time.sleep), 텔레그램 poll timeout 전달·클램프,
허용 명령 검증, 비인가 `chat_id` 거부, AI 브리지 기본 비활성 및 활성화된 `ask_llm`/`handoff` 호출 경로,
비밀값 가리기, atomic 상태 저장, PR-T3(2줄 고정 포맷·compact digest 1메시지·`site_health` 안정 dedupe key·코드포인트/emoji 안전 절단·
비밀값 마스킹·unchanged 0건·worker dedupe 캐시 상한/TTL·opt-in AI 요약·기본 포맷 하위 호환),
웹 QA(정상/404·5xx 깨진 링크·이미지, HEAD→GET 폴백, GET 본문 수신 상한·206 Content-Range·Content-Length 없음·리다이렉트 중간 hop/사설 IP/초과 hop 차단, 과대 이미지,
정규식 ReDoS 위험 패턴 거부·안전 패턴 허용·500KB visible text, URL 민감 query `[REDACTED]`·원본 요청 URL 유지·fragment 제거,
ISSUE→RECOVERED→재발 cycle 키·부분 상태 유실·worker dedupe, `<script>`·`<style>`·주석·속성·`title`/`textarea`/`template`/`noscript` 무오탐 vs 보이는 `$` 탐지,
SSRF/리다이렉트 차단, 안정 dedupe_key·재시도·복구, compact 2줄, worker 통합)을 포함합니다.
원격 스위치(허용 키 화이트리스트·금지 키 문서 전체 거부·HTTPS/allow_hosts/SSRF 가드·상태 저장·재시작 이어받기·
/toggle 허용 목록·`--status` 원격 설정 줄·`web_qa` 공존)을 포함합니다.
현재 테스트 수: 기존 193 + PR-T3 41 + 웹 QA 44 + 웹 QA 리뷰 반영 25 + 웹 QA 차단결함 회귀 4 + 웹 QA 2차 리뷰 반영 4 + 웹 QA 3차 리뷰 반영 2 + 웹 QA 최종 리뷰 반영 2 + 원격 스위치 25 + `/setkey` 19 + 미니 코더 36 = **395** + v2.1.1 신규 97(`test_setkey_security`·`test_env_permissions`·`test_secret_redaction`·`test_mini_coder_diff_security`·`test_mini_coder_large_diff`·`test_mini_coder_external_url`·`test_remote_config_signature`·`test_web_qa_required_selector`·`test_web_qa_response_time`·`test_llm_token_budget`·`test_llm_cache`·`test_watchdog`) = **497** (PR #35 차단결함 회귀 4건 포함).
`/setkey`(기본 모델·커스텀 모델·`openai-compatible` 기존 모델 유지·`off` 해제·2줄 사용법·주입 거부·미지원 provider·비인가 chat_id·`deleteMessage` 실패 시에도 저장/비노출·쓰기 실패 비노출·0o600 원자 저장·CRLF/주석 보존·즉시 반영)을 포함합니다.
미니 코더(비활성 기본·LLM_API_KEY 미설정 안내·미등록 alias 거부·정상 흐름 Draft PR/브랜치 prefix/main 보호·테스트 실패 시 커밋/푸시/PR 0회·원복·차단 경로 7종 포함 29개 경로·prefix 경계·max_files/max_patch_bytes/max_tasks_per_day 초과·날짜별 리셋·search 불일치/다중 일치·심링크·LLM 셸 명령 필드 거부·Draft 강제·본문 1,500 B·비밀값 비노출·worker/telegram `/task` 연결)을 포함합니다.

---

## 10. 원격 스위치 — `remote-config.json` (기본 비활성)

Termux 복붙 없이 설정을 바꾸기 위해, 공개 HTTPS URL 의 `remote-config.json` 에서 **허용 키만** 읽어 반영합니다.
`config.json → remote_config.enabled` 가 `false`(기본)이면 네트워크 요청은 0건입니다.

```json
"remote_config": {
  "enabled": false,
  "url": "https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/main/tools/s21-worker/remote-config.json",
  "allow_hosts": ["raw.githubusercontent.com", "github.com", "objects.githubusercontent.com"],
  "check_interval_seconds": 300,
  "request_timeout_seconds": 15,
  "max_redirects": 3,
  "max_bytes": 32768,
  "signature_url": "",
  "public_key": "",
  "require_signature": false
}
```

**무결성 강화 (v2.1.1)**: `signature_url`(기본 `url + ".sig"`)·`public_key`(PEM 또는 `rsa:<n_b64>:<e_b64>`)·`require_signature` 를 설정하면 문서 원문 bytes 에 대한 RSA PKCS#1 v1.5/SHA-256 서명(`remote-config.sig`, base64)을 검증해 **valid → apply / invalid·누락 → reject** 합니다. 서명 설정이 없으면 기존 보안 검증만으로 fallback.

허용 키 (ONLY — 그 밖의 키가 하나라도 있으면 문서 전체 거부): `modules.<name>.enabled`,
`modules.<name>.interval_seconds`(10..86400), `modules.<name>.format_mode`, `alerts.format_mode`,
`alerts.dedupe_enabled`, `alerts.unchanged_suppression` (그리고 메타데이터 `version`·`notes`·`updated_at`).
`.env`·토큰·`security.allow_hosts`·`auto_update.*`·`commands`·`telegram_commands`·`handoff`·임의 셸은 **절대 바꿀 수 없습니다**.

- HTTPS + `allow_hosts` + SSRF 가드(DNS·리다이렉트 매 홉 검증, `security.follow_safe_request`) 통과 필수
- 마지막으로 검증된 적용값은 `state.json → remote_config.overrides` 에 저장되어 재시작에도 이어집니다.
  원격 문서에서 키를 빼면 로컬 `config.json` 값으로 돌아갑니다.
- 우선순위: 원격 문서 > `/toggle` 상태 > 로컬 `config.json` (`state.interval_overrides` 는 기존처럼 최우선)
- `--status` 의 `원격 설정:` 줄이 활성/비활성 상태를 보여 줍니다. 예시: `remote-config.example.json`

---

## 11. 미니 코더 모드 — `modules/mini_coder.py` (기본 비활성 · Draft PR 전용)

까비·까바 토큰을 아끼거나 한도가 끝났을 때, S21 이 밤새 **작은 수정 → 검증 테스트 → Draft PR** 만 안전하게 수행하는 opt-in 기능입니다.
기본값 `mini_coder.enabled = false` · `LLM_API_KEY` 없으면 안내만 반환(예외·네트워크 호출 0).

- **명령**: `/task <repo_alias> <지시문>` · `/task status` — 인자 없으면 2줄 사용법.
- **LLM 계약**: 기존 `LLMClient` 로 `{"summary": "…", "edits": [{"path", "search", "replace"}]}` JSON 만. 허용 외 필드(예: `commands`)는 거부하고 **LLM 응답의 셸 명령은 절대 실행하지 않음**. 오직 `search` 가 파일에서 정확히 1회 일치할 때만 `replace` 로 치환(0회/다중 일치 거부). `edits ≤ max_files`, `search+replace ≤ max_patch_bytes`.
- **차단 경로(하드코딩 — 설정으로 우회 불가)**: `.env`, `.env.*`, `.git/`, `.github/workflows/`, `AndroidManifest.xml`, `signing/`, `*.keystore`, `*.jks`, `*.pem`, `*.key`, `security.py`, `setkey.py`, `mini_coder.py`, `worker.py`, `telegram_bot.py`, `secrets`, 절대 경로, `..`, 심링크. `allowed_path_prefixes` 가 비어 있지 않으면 그 prefix 안만 허용.
- **최종 DIFF 보안 게이트 (v2.1.1)**: `LLM proposal → path validation → file modification → git diff → FINAL SECURITY SCAN → tests → SECOND SECURITY SCAN → Draft PR`
  - 민감정보(`API_KEY`·`SECRET`·`TOKEN`·`PASSWORD`·`PRIVATE_KEY`·`ACCESS_TOKEN`·`AUTHORIZATION`·`BEARER`·`BEGIN … PRIVATE KEY`·`AWS_ACCESS_KEY`·`GITHUB_TOKEN`·`TELEGRAM_BOT_TOKEN`) · 위험 코드(`eval(`·`exec(`·`os.system(`·`subprocess`·`shell=True`·`chmod`·`curl`·`wget`·`powershell`·base64 decode·동적 import) · 신규 외부 URL(`allowed_url_hosts` 화이트리스트) · 변경량(`max_changed_files` 기본 5 · `max_changed_lines` 기본 600)을 검사
  - 탐지 시 **값 미출력**으로 차단: `SECURITY BLOCK` / 사유 1줄 / `PR creation cancelled.` (파일 원복, 커밋·푸시·PR 0회)
- **브랜치/PR**: `main`/`master` 직접 커밋·푸시 금지. 항상 `branch_prefix + slug + timestamp` 새 브랜치 → **항상 Draft PR(`draft: true`)만**. PR 본문 ≤ 1,500 B, 모든 응답·본문·로그는 `SecretRedactor` 마스킹.
- **검증 게이트**: 하드코딩 프로파일 `python_unittest` / `py_compile` 만 `shell=False`(argv, `git`·`python3` 외 실행 금지)로 실행. 실패 시 커밋·푸시·PR 0회, 수정 원복, 2줄 실패 요약.
- **일일 상한**: `state.json → mini_coder.daily_count` 에 날짜별 기록(KST 기준 날짜가 바뀌면 리셋), `max_tasks_per_day` 초과 시 거부.
- **테스트**: `Runner` / `GitHubClient` / LLM 을 전부 목으로 바꿔 외부 네트워크·실제 푸시 없이 검증.

```json
"mini_coder": {
  "enabled": false,
  "allowed_repos": {
    "kkabi-remote-web": {"repo": "narcionv-dev/kkabi-remote-web", "test_profile": "python_unittest"}
  },
  "allowed_path_prefixes": ["tools/s21-worker"],
  "max_files": 5,
  "max_patch_bytes": 16384,
  "max_tasks_per_day": 20,
  "open_draft_pr": true,
  "branch_prefix": "bot/s21-task-",
  "timeout_seconds": 120
}
```

`allowed_repos` 항목은 `repo`·`test_profile`(하드코딩된 2종만) 외에 선택 `base_branch`(기본 `main`)·`work_dir`(기본 `base_dir/mini_coder_work/<alias>`)을 받습니다. `work_dir` 가 없으면 `https://github.com/<repo>.git` 을 `git clone` 합니다(공개 저장소 또는 이미 인증된 git 설정 기준 — 비공개 저장소는 미리 clone 해 둔 `work_dir` 를 지정). `open_draft_pr: false` 면 브랜치 푸시까지만 하고 PR 은 생략합니다(비-Draft PR 은 만들지 않음).

### 1단계 MVP 자기개선 스킬 (`mini_coder.self_improve`, 옵트인 기본 `false`)

```json
"self_improve": {
  "enabled": false,
  "repo_map": true, "lessons": true, "auto_fix": true,
  "max_fix_attempts": 2, "verify_timeout_seconds": 60,
  "slice_radius_lines": 30, "outline_max_lines": 40, "error_context_lines": 10,
  "lessons_max_records": 200, "lessons_max_inject": 3,
  "lessons_path": "state/lessons.jsonl"
}
```

- **repo-map**: 파일 전문 대신 시그니처 목차 + 지시문 키워드에 맞는 심볼 주변 ±30줄 슬라이스(예산 안에서 반경 자동 축소). 관련 없는 파일은 경로 목록만. `ast.parse` 실패 시 정규식 폴백.
- **lessons.jsonl**: 검증 실패(`ci`)·보안 차단(`guard`) 시 태그·증상(≤80자)·수정 요약(≤120자) 기록. 200건 FIFO · `SecretRedactor` 통과 · 원자적 쓰기. 다음 프롬프트에는 태그가 **정확히 일치**하는 최대 3건만 주입(없으면 생략).
- **자율 테스트-수정 루프**: Draft PR 전 `py_compile` + **변경 관련 테스트만**(전체는 CI 위임) · 실행당 **60초 강제 타임아웃** · 실패 시 오류 위치 ±10줄 발췌로 최대 **2회** 자율 수정 · 동일 오류 시그니처 반복 시 즉시 중단. 상한(`max_fix_attempts≤2`, `verify_timeout_seconds≤60`, `lessons_max_records≤200`, `lessons_max_inject≤3`)은 코드로 강제.

---

## 12. v2.1.1 통합 개선 요약

- **`/setkey` 보안**: 전체 키 출력 금지(`****ABCD` 끝 4자리만)·`/setkey status`·삭제 실패 시 `setkey: source message deletion failed` 로그만·`.env` 백업(0o600)·시작 시 `.env` 권한 자동 0600(실패 시 `WARNING: .env permissions are not secure`)
- **Secret redaction**: Bearer·Authorization(Basic 포함)·Telegram·GitHub·cookie·password·private key → `***`/`[REDACTED]`, 예외 traceback 마스킹
- **Remote config 서명 검증** (§10), **Web QA v2** (`required_text`·`required_selectors`·`forbidden_script_patterns`·`max_response_time_ms`·content-type·timeout·title/empty page·redirect 기록), **LLM Token Saver** (`llm.budgets`·`llm.cache`), **Watchdog** (`run_watchdog.py`), **`/status` v2** (Uptime·Last cycle·Memory·Modules·Last Web QA·Errors 24h — 기존 줄도 유지)
- 기존 `config.json`·`.env`·`state.json` 구조와 395개 테스트 100% 호환 (새 설정 키는 전부 기본값 폴백)

---

## 13. 자기 업데이트 — `/update` + `update.sh` (`modules/self_update.py`, 기본 비활성)

`self_update.enabled` 는 기본 `false` 이고 **원격 스위치(remote-config)로는 켤 수 없습니다**(로컬 `config.json` 에서만).
`/update` 는 허용된 `TELEGRAM_CHAT_ID` 의 메시지만 처리하며, 불일치하면 조용히 무시합니다.

```json
"self_update": {
  "enabled": false,
  "repo_dir": "",
  "remote": "origin",
  "branch": "main",
  "git_timeout_seconds": 60,
  "test_timeout_seconds": 120
}
```

- **`repo_dir`** 가 비면 `base_dir` 이 속한 git 저장소 → 없으면 `~/repos/kkabi-remote-web`(Termux 기본 클론) 순으로 찾습니다.
- `/update` · `/update check`: `git fetch <remote> <branch>` 후 `HEAD` 와 `<remote>/<branch>` 를 비교해 새 커밋 수·최신 커밋 1줄 요약 (읽기 전용).
- `/update apply`:
  1. dirty worktree · 다른 브랜치 · 로컬 ahead → 거부.
  2. `git pull --ff-only <remote> <branch>`.
  3. 워커 폴더(`~/s21-worker`)가 저장소 `tools/s21-worker` 와 다르면 추적 코드 파일만 복사 — `.env`·`config.json`·`state.json`·`commands.json`·`remote-config.json`·`*.log` 는 절대 쓰거나 지우지 않음(심볼릭 링크 대상 거부).
  4. `python3 -m unittest discover -s <base_dir>` (argv 리스트, `shell=False`, 기본 120s). ✓ 통과 시 `restart_required` → 다음 루프에서 `os.execv(sys.executable, [*sys.argv])` 로 같은 인자·환경에서 스스로 재시작. ✗ 실패 시 `git reset --hard <prev_head>` + 복사 파일 원복 롤백 후 보고하고 재시작하지 않음.
- `state.json → self_update.restart_requested` 를 저장해 두므로 재시작 직전에 죽어도 다음 기동에서 이어서 `os.execv` 합니다. `execv` 실패 시 안내 로그 + 텔레그램 + exit 75.
- 모든 출력은 `SecretRedactor` 를 거치고 텔레그램 메시지는 최대 4줄입니다.
- **`update.sh`** (Termux 1회 실행으로 첫 `git` 클론과 `~/s21-worker` 를 연결):
  `bash tools/s21-worker/update.sh [--repo-dir DIR] [--worker-dir DIR] [--no-restart]` — fetch → ff-only pull → 코드 복사(보호 파일 제외) → unittest(실패 시 reset --hard + 원복, 재시작 안 함) → 기존 worker PID(SIGTERM→최대 30s→SIGKILL) 확인 후 `nohup python3 worker.py` 1개 기동. `run_watchdog.py` 가 보이면 watchdog 재기동을 기다립니다.
- 테스트: `test_self_update.py` 41개 추가 → 전체 **625**개.

---

## 14. 워커 건강·로그 정리 + 단일 실행 락 (`modules/worker_health.py` · `instance_lock.py`)

**단일 실행 락(항상 켜짐)**: `worker.py` 를 시작하면 `base_dir/worker.lock` 에 `fcntl.flock(LOCK_EX | LOCK_NB)` 를 잡습니다. 이미 다른 인스턴스가 실행 중이면 `[WARN] another s21-worker instance is running (pid=...) — exiting` 로그만 남기고 **즉시 exit 0**(텔레그램 알림 없음 · `getUpdates` 409/중복 응답 · state.json 동시 쓰기 차단). `--status` 는 락 없이 조회 가능합니다. `/update` 자기 재시작(`os.execv`) 때는 락 FD 를 먼저 닫아 새 프로세스가 바로 재획득합니다(자기 데드락 없음). `fcntl` 이 없는 환경에서는 PID 파일 fallback 으로 동작합니다.

**워커 건강 모듈(기본 비활성 · 0토큰 · 외부 네트워크 0회)**:

```json
"worker_health": {
  "enabled": false,
  "interval_seconds": 3600,
  "log_max_bytes": 5242880,
  "log_keep_backups": 3,
  "disk_min_free_mb": 500,
  "mem_max_mb": 200,
  "cooldown_seconds": 21600
}
```

- `worker.log` 가 `log_max_bytes`(기본 5 MB)를 초과하면 **copytruncate** 회전(내용을 `worker.log.1` 로 복사 후 원본 truncate) — `nohup python3 worker.py >> worker.log` 열린 append 핸들과 호환. 백업은 `log_keep_backups`(기본 3)개까지 유지합니다.
- 디스크 여유(`shutil.disk_usage`) < `disk_min_free_mb`(기본 500 MB) 또는 현재 프로세스 RSS(`/proc/self/status` VmRSS) > `mem_max_mb`(기본 200 MB) 이면 텔레그램 경고. 종류별 `cooldown_seconds`(기본 6시간) 동안 중복 알림을 억제합니다.
- 미니 코더 `python_unittest` 프로파일은 편집 경로 아래 `test_*.py` 가 있는 디렉터리를 `unittest discover -s` 시작점으로 자동 선택합니다(예: `tools/s21-worker/modules/x.py` 수정 → `-s tools/s21-worker`; 없으면 기존 `.`).
- 테스트: `test_worker_health.py` 37개 + `test_mini_coder.py` 회귀 1개 추가 → 전체 **687**개.

## 15. S21 지표 위젯 (`modules/status_metrics.py` — 기본 비활성 · opt-in)

배터리·RSS·디스크·로그 크기·s21-task-queue 카운트·플래그·AI provider 상태와 시간대별 위젯 문구를
**900초(15분)** 마다 Cloudflare Worker `POST /metrics` 로 덮어쓰기 push 합니다(하루 96 write).

```json
"status_metrics": {
  "enabled": false,
  "interval_seconds": 900,
  "relay_url": "",
  "metrics_path": "/metrics",
  "request_timeout_seconds": 10,
  "ticker": {},
  "ticker_file": "",
  "schedule_file": "",
  "max_ticker_chars": 360,
  "dinner_schedule": {
    "enabled": true,
    "url": "https://narcionv-dev.github.io/kkabi-office/dinner/",
    "allow_hosts": ["narcionv-dev.github.io"],
    "cache_ttl_seconds": 21600,
    "timeout_seconds": 5,
    "max_bytes": 262144
  },
  "news": {
    "enabled": true,
    "feeds": [
      "https://www.yna.co.kr/rss/news.xml",
      "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko"
    ],
    "allow_hosts": ["www.yna.co.kr", "news.google.com"],
    "timeout_seconds": 5,
    "cache_ttl_seconds": 1800,
    "max_items": 5,
    "item_max_chars": 60
  },
  "news_status": {
    "enabled": true,
    "output_repo": "",
    "repo_dir": "",
    "timeout_seconds": 5,
    "cache_ttl_seconds": 900,
    "max_bytes": 262144
  },
  "gh_status": {
    "enabled": true,
    "repos": [],
    "max_repos": 5,
    "timeout_seconds": 5,
    "cache_ttl_seconds": 900,
    "max_bytes": 262144
  },
  "queue": {},
  "queue_file": "",
  "flags": {},
  "flags_file": "",
  "allow_hosts": ["workers.dev"]
}
```

- 켜면 `relay_url`(`config.modules.status_metrics.relay_url`) → `.env`의 `RELAY_URL` → `.env`의 `WORKER_BASE_URL` 순으로 URL을 찾고(뒤쪽 공백·끝 `/` 제거, 모두 https + `allow_hosts` 엄격 검증), 토큰은 `.env`의 `RELAY_TOKEN`(또는 `KKABI_REMOTE_RELAY_TOKEN`)을 씁니다. 없으면 네트워크 요청 0회로 건너뛰고 로그·상태에만 남깁니다. HTTP 오류·타임아웃은 예외를 삼키고 로그만 남깁니다.
- 텔레그램 `/digest` 와 `/status` 끝 1줄에 `relay_url 설정됨(config|RELAY_URL|WORKER_BASE_URL)` / `미설정`, `token 설정됨` / `미설정`, `마지막 전송: OK (HTTP 200)` 또는 실패 코드(`missing_relay_url` · `missing_token` · `invalid_relay_url` · `http_401` 등)가 표시되며 URL·토큰 원문은 절대 노출하지 않습니다.
- 텔레그램에서 토큰 설정: `/setkey relay <RELAY_TOKEN>` — `.env` 에 `RELAY_TOKEN` 한 줄만 0o600 원자 저장(원문 메시지 삭제·마스킹·다른 키 보존)하고 `worker.env`·`status_metrics.env` 를 즉시 갱신하며 `state.last_run["status_metrics"]` 를 비워 다음 사이클에 곧바로 `POST /metrics` 가 나가게 합니다.
- 텔레그램에서 URL 설정: `/setrelay <https://...workers.dev>` — `.env` 에 `RELAY_URL` 한 줄만 0o600 원자 저장(다른 줄 원문 보존)하고 `worker.env`·`status_metrics.env` hot-reload + `state.last_run["status_metrics"]` 예약을 비워 다음 사이클에 곧바로 `POST /metrics` 가 나갑니다. 끝 `/` 와 정확한 `/metrics` 경로만 정규화로 제거하며, 그 외 경로·쿼리·http·`*.workers.dev` 밖 호스트·비 443 포트·userinfo 는 거부하고 `.env` 를 건드리지 않습니다. `config.modules.status_metrics.relay_url` 이 비어 있지 않으면 config 가 우선임을 응답에 표시합니다.
- `relay_url` 은 **https + `allow_hosts`(기본 `*.workers.dev`)** 만 허용하며 토큰은 `Authorization` 헤더로만 보냅니다.
- `ticker` 는 `ticker.example.json` 모양의 4슬롯(`morning`·`day`·`evening`·`night`) × `title`·`news`·`schedule`·`note`.
  `ticker_file`(기본 `base_dir` 기준 상대경로) → 인라인 `ticker` 덮어쓰기 순서로 읽고, 길이 제한(`max_ticker_chars`, 기본 360자 · 최대 400자)과
  `SecretRedactor` 이중 마스킹을 거칩니다. 수동으로 적은 값이 항상 자동 채움보다 우선합니다.
- **실시간 뉴스 5개 자동 채움**(토큰 0원): `news` 가 `enabled: true`(기본)이면 `news` 칸이 비어 있는 슬롯에만
  무료 공개 한국 뉴스 RSS(기본 연합뉴스 `www.yna.co.kr/rss/news.xml` → Google 뉴스 `news.google.com`, 키 불필요)에서
  최신 헤드라인 최대 5개(`max_items`)를 `" · "` 로 이은 한 줄로 채웁니다. 호스트는 `news.allow_hosts` 화이트리스트와
  `security.follow_safe_request`(SSRF 가드)로 검증하고 타임아웃 5초·응답 512KB 상한·DOCTYPE/ENTITY 거부 XML 파싱을 씁니다.
  RSS 는 `cache_ttl_seconds`(기본 1800초 = 30분) TTL 캐시로 묶고, 실패·오프라인은 조용히 빈 문자열을 유지하며
  기존 `POST /metrics` push 는 절대 실패시키지 않습니다. 헤드라인 항목당 `item_max_chars`(기본 60자)로 자릅니다.
- **휴무일정**: `schedule_file`(예: `schedule.example.json`)에 `{"today": "오늘 휴무: (이름)", "tomorrow": "내일 휴무: (이름)"}`
  한 줄 JSON 을 두면 빈 `schedule` 칸에 KST 오늘·내일 일정을 `" · "` 로 채웁니다(날짜 키 `{"2027-01-01": "..."}` 형식도 지원).
  파일이 없거나 비어 있으면 지어내지 않고 빈 값으로 둡니다.
- **`/dinner/` 휴무 자동 연동**(토큰 0원 · 기본 켜짐): `schedule_file` 이 비어 있으면 `dinner_schedule.enabled: true`(기본)일 때
  명동점 저녁식사 체크 페이지(`https://narcionv-dev.github.io/kkabi-office/dinner/`) HTML 의 `DEFAULT_SCHEDULE` 에서
  KST 오늘·내일 `d("off", "early", "memo")` 를 정규식으로 방어적으로 파싱해 `오늘(1/1) 휴무 승연·가빈·… · 메모 신정 | 내일(1/2) 휴무 …`
  같은 **한 줄**(Worker 400 을 피하려 `\n` 없음 · 400자 상한)로 빈 `schedule` 칸을 채웁니다. 호스트는 `dinner_schedule.allow_hosts` 와
  `security.follow_safe_request`(SSRF 가드)·타임아웃 5초·응답 256KB 상한으로 검증하고, `cache_ttl_seconds`(기본 21600초 = 6시간) TTL 캐시로
  묶으며(실패 결과도 캐시 · 자정이 지나면 캐시된 날짜 map 에서 오늘/내일을 다시 고름) 실패·날짜 미존재는 조용히 빈 값으로 둡니다.
  우선순위는 수동 `ticker_file`/`ticker` → `schedule_file` → `/dinner/` 자동입니다.
- **선택 모듈 2개(`news_status`·`gh_status` · 기본 켜짐 · 실패 시 조용히 생략)**: payload에 작은 객체 2개를 덧붙입니다.
  ⚠️ **Worker를 먼저 배포**한 뒤 S21을 갱신하세요(예전 Worker는 모르는 최상위 필드를 400으로 거부).
  · `news_status {date, issue, state, pr}` — KST 오늘 주니어 신문 발행 상태.
    우선순위: 로컬 공개 HTML(`repo_dir` 또는 `modules.junior_news.html_repo_dir`의 `issues/YYYY-MM-DD.html`) →
    오늘자 `modules.junior_news` 상태(`last_issue.url`의 `/pull/N` → `pr_open`, `dry_run` → `draft`) →
    `GITHUB_TOKEN`으로 `narcionv-dev/junior-news-web` read-only GET(발행 파일 → 오늘자 열린 PR) → `pending`.
    `state` 는 `published`(공개됨) · `pr_open`(PR 머지 대기) · `draft`(dry-run 초안만) · `pending`(오늘 발행 전/미발행) · `unknown`.
    토큰·근거가 없으면 필드를 생략합니다.
  · `gh_status {open_prs, ci_ok, ci_fail, ci_pending}` — 저장소별 `GET /pulls?state=open`(열린 PR 수) +
    `GET /actions/runs`(workflow 별 최신 run 성공/실패/대기 집계) 온리 read-only GET 2회/저장소.
    저장소 목록은 `gh_status.repos` → `mini_coder.allowed_repos` → `github_watcher.repos` → 기본(`narcionv-dev/kkabi-remote-web`·`junior-news-web`·`kkabi-office`) 순으로 최대 `max_repos`(기본 5)곳.
    `GITHUB_TOKEN`이 없거나 모든 조회가 실패하면 필드를 생략하고, 일부만 실패하면 성공한 쪽만 값으로 넣고 나머지는 `null` 입니다.
  · 두 모듈 모두 `cache_ttl_seconds`(기본 900초) TTL 캐시이고 `Authorization` 헤더에만 토큰을 쓰며 토큰·오류 스택은 로그·payload에 남기지 않습니다.
- `slot` 은 KST 기준 `morning` 06~11 · `day` 11~19 · `evening` 19~24 · `night` 00~06 자동 판정.
- `queue` 카운트는 `queue_file`(JSON: `{"open":0,"running":0,"done":0,"failed":0}`) 또는 인라인 `queue` 에서 읽고,
  `flags` 는 워커 config 의 모듈 on/off·`issue_queue.enabled`·`mini_coder.max_tasks_per_day` 와 `flags_file`/`flags` 를 요약합니다(값 bool/int만).
- `ai` 는 `LLM_PROVIDER`·`LLM_API_KEY`·`GROQ_API_KEY`·`OPENROUTER_API_KEY` 의 **존재 여부만** 요약하며 키 원문은 넣지 않습니다.
- KWGT 위젯 수식·Flow 설정은 [`docs/kwgt-widget.md`](docs/kwgt-widget.md), Worker 계약은 `worker/README.md` 를 본다.
- 테스트: `test_status_metrics.py` (시간대·배터리·sysfs 폴백·뉴스 RSS 파싱/TTL/실패 무시·휴무일정 파일·`/dinner/` 휴무 자동 파싱/6시간 TTL/실패 무시·Worker 400 교차 검증·선택 모듈 `news_status`/`gh_status`·크기/필드 검증·마스킹·push 실패 비전파·relay URL 폴백·`/digest` 진단·AST 무해성). `/flag` 의 `status_metrics.enabled` 1탭 토글(`flag:7:on|off`)로도 켜고 끌 수 있으며(기본 false · ON 직후 첫 push), 자세한 검증은 `test_flag_status_metrics.py`.

## 16. 위젯 1탭 원격 업데이트 (`modules/widget_update.py` — 기본 비활성 · opt-in)

S26 Ultra 홈 화면 위젯이 Worker `POST /widget/update-apply` 로 넣은 고정 요청 1건을
**60초(`interval_seconds`)마다** `GET /widget/update-apply/next` 로 폴링해 가져오고, 대기 요청
(`200` + JSON `pending: true`)이 있을 때만 기존 `self_update.py` 의 안전한 apply 경로
(ff-only pull → unittest 통과 후에만 재시작, 실패 시 롤백)를 호출합니다.

```json
"widget_update": {
  "enabled": false,
  "interval_seconds": 60,
  "relay_url": "",
  "request_timeout_seconds": 10,
  "allow_hosts": ["workers.dev"]
}
```

- 기본은 `enabled: false` — 꺼져 있으면 네트워크 요청 0회·apply 0회. 켜려면 `config.json` 의
  `modules.widget_update.enabled=true` 로 둡니다.
- `relay_url` 은 `modules.widget_update.relay_url` → `.env` `RELAY_URL` → `.env` `WORKER_BASE_URL` 순으로 찾고
  `status_metrics.validate_relay_url()` 로 https + `allow_hosts`(기본 `*.workers.dev`)만 허용합니다.
  토큰은 `.env` `RELAY_TOKEN`(또는 `KKABI_REMOTE_RELAY_TOKEN`)만 씁니다. `/setkey relay`·`/setrelay` 직후 env 사본도 hot-reload 됩니다.
- 응답 처리: `204` 대기 없음(무동작) · `200` + `pending: true` → apply 1회 · 그 밖의 200(형식 불일치)·
  `401`/`429`/`5xx`·타임아웃 → apply 없이 오류만 기록(워커 비중단). `self_update.enabled=false` 면 apply 를 건너뜁니다.
- apply 가 `restart_required=True` 를 돌려주면 텔레그램 `/update apply` 와 같은 `self_update.restart_requested`
  상태를 세워 `os.execv` 로 재시작합니다. 로그·상태에는 상태 이름만 남기고 토큰·URL·응답 본문·명령 출력은 넣지 않습니다.
- `/digest` 에 `🔁 위젯 원격 업데이트 — … · 마지막: 대기 없음 (HTTP 204)` 같은 진단 1줄이 붙습니다.
- `/flag` 의 `widget_update.enabled` 1탭 토글(`flag:8:on|off`, `🟢 원격 업데이트 ON` / `⚪ 원격 업데이트 OFF`)로도 켜고 끌 수 있으며
  (기본 false · ON 직후 첫 폴링이 다음 사이클에 바로 나감 · 재시작 시 config.json 값 복원), 자세한 검증은 `test_flag_widget_update.py`.
- 테스트: `test_widget_update.py` (설정 기본값·`config.example.json` 미러·폴링 204/200/오류/타임아웃·apply 호출 조건·
  비활성 무동작·토큰/URL 비노출·`worker.py` 배선·`self_update` 연동·AST 무해성).

## 17. 신규 선택 모듈 5종 (`geo_audit` · `winner_watch` · `security_scan` · `ssl_cert_watch` · `release_watch` — 기본 비활성 · opt-in)

`config.example.json` 에 설정 예시가 있는 신규 독립 모듈 5종을 `worker.py` 에 **지연 로더(`OptionalModuleProxy`)** 로 배선했습니다.

| 모듈 | 기본 주기 | 하는 일 |
| --- | --- | --- |
| `geo_audit` | 21600s | robots.txt AI 크롤러 정책·meta·JSON-LD·llms.txt·본문 구조 감사 |
| `winner_watch` | 600s | 경품 당첨 발표 페이지에서 '당첨·발표·선정' 글 감지 |
| `security_scan` | 21600s | 로컬 파일에서 시크릿·위험 코드 패턴 스캔(원문 미노출) |
| `ssl_cert_watch` | 21600s | HTTPS 인증서 만료 D-day 단계 알림·오류 경보 |
| `release_watch` | 3600s | GitHub 저장소 새 릴리스·태그 감시(읽기 전용) |

- **기본 `enabled: false`** — 꺼져 있으면 5종 모듈은 **import·인스턴스 생성·실행·네트워크 호출·예외가 모두 0회**입니다(지연 로더만 등록).
  켜려면 `config.json` 의 `modules.<name>.enabled=true` 로 둡니다(불리언 `true` 만 활성).
- 켠 모듈은 첫 실행(`check()`) 때 실제 모듈을 import 해 기존 `check(config, state) -> (alerts, state)` 계약 그대로 실행하고,
  알림은 기존 `deliver_alerts`(dedupe·unchanged 억제·redactor) 경로를 그대로 탑니다.
- 모듈별 실패 격리: 설정 오류(`ModuleError` 계열)·import 실패·`check()` 밖(알림 발송·후처리)의 예기치 못한 예외도
  해당 모듈만 `ok: false` 로 기록하고 다른 모듈·메인 루프는 계속 돕니다. 로그·state 에 토큰·시크릿 원문은 남지 않습니다.
- `/status` 의 `모듈:` 목록에 5종이 기존 모듈과 같은 형식(` - geo_audit: 비활성 · 21600s · 아직 실행 안 함`)으로 표시됩니다.
- `/setkey` 등으로 env 가 바뀌면 프록시와 이미 로드된 실제 모듈의 env 사본도 함께 갱신됩니다.
- 테스트: `test_worker_five_modules_wiring.py` (기본 비활성 무 import·무 실행·무 네트워크 · DEFAULT_CONFIG/config.example.json 정합성 ·
  worker.py top-level import 없음(AST) · 5종 enabled 시 지연 import·실행 · 설정/import/예상 외 예외 격리 · 시크릿 비노출 · `/status` · env 동기화).
- `/flag` 1탭 토글: `geo_audit.enabled`(index 9) · `release_watch.enabled`(index 10) · `ssl_cert_watch.enabled`(index 11) · `security_scan.enabled`(index 12).
  ON 이면 다음 사이클에 `OptionalModuleProxy` 가 즉시 지연 import·실행하며, `config.json` 대상이 비어 있거나 `example.com` 자리표시자·빈 `root` 면
  런타임에서 실제 기본값(geo_audit 2곳 · release_watch 2저장소 · ssl_cert_watch 3호스트 · security_scan `.`)으로 보완합니다(사용자 값 보존 · config.json 원문 불변).
  자세한 검증은 `test_flag_four_modules_toggle.py`.
