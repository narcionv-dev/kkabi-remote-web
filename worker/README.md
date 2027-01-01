# 까비 리모트 웹 중계 Worker

공기계 안드로이드 앱과 원격(까비/원격 브라우저) 사이를 잇는 Cloudflare Worker입니다.
앱이 **동적 폴링**(작업 중·마지막 명령 완료 뒤 30초 유예 창 0.75초 / 유휴 7초 / 저전력 대기 30초)으로 `GET /next`를 폴링해 명령을 가져가므로 기기 쪽 포트를 열 필요가 없습니다.

```
[원격]  POST /cmd  ──▶  KV CMDQ (키 하나 `queue`, TTL 120초)  ◀── 동적 폴링  GET /next  [공기계 앱]
[원격]  GET /result/:id  ◀──  메모리+Cache API(300초) → KV RESULTS (TTL 600초)  ◀──  POST /result  [공기계 앱]
```

> **KV `list`는 쓰지 않습니다.** 무료 플랜에서 `list`는 1,000회/일, `get`은 100,000회/일입니다.
> 고정 3초 폴링은 하루 28,800회라 `list`로 큐를 훑으면 첫날 바로 한도가 차고, 한도를 넘으면
> `GET /next`가 500으로 막힙니다(2026-12-16 실제 장애). 그래서 큐는 **`queue` 키 하나에
> `RelayCommand[]` JSON 배열**로 두고 `get`/`put`/`delete`만 씁니다. 비어 있는 큐의 폴링은
> `get` 1회로 끝나고 쓰기·삭제는 0회입니다. v0.6.0부터는 결과 읽기를 메모리+Cache API에 300초
> 캐시하고, 같은 내용의 결과는 해시 비교로 `put`을 건너 뜁니다(아래 “KV 연산 수”).
>
> **v0.7.0 — `/status` 관측 상태는 KV에 쓰지 않습니다.** `lastPollAt`·`queueLen`·모드·heartbeat·
> ACK 같은 생사 관측은 아이솔레이트 메모리에만 두고(`volatile: true`, `observationSource: "isolate_memory"`)
> `/next`·`/status`는 KV `put`·`delete`·`list` 0회입니다. 자세한 이유와 계산은 아래
> “`GET /status`”와 “KV 연산 수”를 보세요.

## API

모든 경로에 `Authorization: Bearer <RELAY_TOKEN>`이 필요합니다. 토큰이 없거나 틀리면 `401`.
(예외: `GET /metrics`는 `METRICS_READ_TOKEN`이 설정돼 있으면 **그 읽기 전용 토큰만** 허용합니다.)

| 메서드·경로 | 본문 / 쿼리 | 응답 |
| --- | --- | --- |
| `POST /cmd` | `{ "cmd": "open", "args": { "url": "https://…" }, "id"?: "…", "commandId"?: "…", "issuedAt"?: ms, "expiresAt"?: ms, "attempt"?: 1~100 }` | `202 { ok, id, cmd, at }` · DO 모드가 `paused`면 `409 { ok:false, error:"queue_paused" }` |
| `GET /next` | 선택: `?process=&poll=&webview=&screen=&mode=` 또는 `X-Relay-*` 헤더 | `200 { command: { id, cmd, args, at, issuedAt?, expiresAt?, attempt?, pickedUpAt } }` · 대기 없음이면 `204` |
| `POST /result` | `{ "id": "…", "cmd": "open", "ok": true, "data": {…}, "error": null, "issuedAt"?: ms, "pickedUpAt"?: ms, "executedAt"?: ms, "reportedAt"?: ms, "process"?: "…", "poll"?: "…", "webview"?: "…", "screen"?: "…" }` | `201 { ok, id, at }` |
| `GET /result/:id` | 선택(PR-T1): `?compact=1`·`?maxChars=100~4000`·`?sinceHash=<64hex>`·`If-None-Match` | `200 { id, cmd, ok, data, error, at, issuedAt?, pickedUpAt?, executedAt?, reportedAt? }` + `x-result-source: memory\|edge\|kv` · 없으면 `404` + `Retry-After: 1`·`hint` · opt-in 시 `ETag`/`304`·`sinceHash`(eval 결과 제외 — 아래 “토큰 절약 옵트인 응답”) |
| `POST /upload` (v0.8.0) | `{ "filename": "…", "mime": "image/png", "data": "<base64>" }` | `201 { ok, file_id, filename, mime, size, ttlSeconds, expiresAt }` · 잘못된 MIME·base64는 `400`, 4MB 초과는 `413` |
| `GET /file/:id` (v0.8.0) | — | `200 { ok, file_id, filename, mime, size, data }` · **읽자마자 삭제(단발)** · 없거나 만료·이미 소비면 `404 { ok:false, error:"not_found", hint }` |
| `GET /status` | 선택(PR-T1): `?compact=1`·`?maxChars=100~4000`·`?sinceHash=<64hex>`·`If-None-Match` | `200 { ok, volatile: true, observationSource: "isolate_memory", observed, alive, health, lastPollAt, lastCommandAt, lastCommandFinishedAt, lastErrorAt, mode, queueLen, process, poll, webview, screen, ageMs, time, kvEstimate }` · opt-in 시 `ETag`/`304`·`sinceHash`·compact |
| `GET /health` | — | `200 { ok, service, time, backend, backendReason }` (`backend`: `kv\|do`, 앱은 `ok`·`service`만 봄) |
| `POST /metrics` | S21 지표 JSON(최대 16KB, 아래 스키마) | `200 { ok, key, at }` · 인증은 `RELAY_TOKEN`만 · 400/413/503 |
| `GET /metrics` | — | `200` 최신 지표 JSON (`application/json`, `Cache-Control: no-store`) · 없으면 `404 { ok:false, error:"not_found" }` · 인증은 `METRICS_READ_TOKEN`(설정 시) 또는 `RELAY_TOKEN` |
| `POST /widget/update-apply` | 빈 본문 또는 `{}` 만(그 외 `400`) | `202 { ok:true, queued:true, cooldown_sec:60 }` · 60초 쿨다운 중이면 `429 { ok:false, error:"cooldown", retry_after_sec:N }` · 인증은 `RELAY_TOKEN`만 · 401/400/429/503 |
| `GET /widget/update-apply/next` | — | `200 { ok:true, pending:true, requested_at, consumed_at }`(대기 요청 1건 소비 후 `pending:false` 로 바꿔 저장 — at-most-once) · 없으면 `204` · 인증은 `RELAY_TOKEN`만 · 401/503 |

### S21 지표 위젯 — `POST /metrics` · `GET /metrics` (opt-in)

S21 Termux 의 `status_metrics` 모듈이 15분(900초)마다 최신 지표 1건을 `POST /metrics` 로 덮어쓰고,
갤럭시 홈 화면 KWGT 위젯이 `GET /metrics` 로 읽는다. 저장은 `RESULTS` KV의 **단일 키 `s21_metrics_latest`** 에
정규화된 JSON 문자열로만 하며(`list` 0회, 키 추가 없음), 900초 간격이면 하루 96 write 로 무료 한도(1,000/일) 안이다.
기존 `/cmd`·`/next`·`/result`·`/status`·`/upload`·`/file/:id` 경로와 큐 구조는 바뀌지 않는다.

**인증**
- `POST /metrics`: 기존 `RELAY_TOKEN`만(`METRICS_READ_TOKEN`으로는 401).
- `GET /metrics`: `METRICS_READ_TOKEN`이 비어 있지 않으면 **그 토큰만**, 미설정이면 `RELAY_TOKEN`만.
  둘 다 비어 있으면 401 — 무인증 공개는 없다.

**본문 상한·검증** (실패는 모두 `{ ok:false, error }`)
- 최대 **16KB(UTF-8 바이트)** — 초과 시 `413`.
- 빈 본문·잘못된 UTF-8/JSON·배열/원시값 → `400`.
- 필수 8필드만 허용(모르는 필드·누락 필드 `400`):
  `updated_at`(ISO 8601 + 시간대) · `slot`(`morning\|day\|evening\|night`) ·
  `device { battery_pct:0~100\|null, charging:bool\|null, temp_c:-50~150\|null }` ·
  `worker { rss_mb\|null, disk_free_mb\|null, log_bytes:int\|null, interval_seconds:10~86400\|null }` ·
  `queue { open, running, done, failed }`(모두 0 이상 정수) ·
  `flags`(키 `^[a-z][a-z0-9_.-]{0,63}$` · 값 bool 또는 정수 · 최대 32개) ·
  `ai { provider:string\|null, configured:bool, groq:bool, openrouter:bool }` ·
  `ticker { morning, day, evening, night }` 각 `{ title, news, schedule, note }`(400자 이하 문자열, 제어문자 불가).
- 선택 2필드(생략 또는 `null` 허용 — 기존 8필드만 보내는 클라이언트는 그대로 `200 OK`):
  `news_status { date:"YYYY-MM-DD"\|null, issue:0~99999\|null, state:"published"\|"pr_open"\|"draft"\|"pending"\|"unknown", pr:1~999999\|null }` ·
  `gh_status { open_prs, ci_ok, ci_fail, ci_pending }`(각 0~1000 정수 또는 `null`).
  모르는 키·범위 밖 값·달력에 없는 날짜는 `400`. 없으면 저장 결과에도 키를 만들지 않는다.
- `ghp_`·`github_pat_`·`sk-`·`AIza`·`xox`·JWT·텔레그램 봇 토큰·`Bearer …`·`api_key=`·`?token=` 같은
  비밀값 패턴이 문자열에 하나라도 보이면 `400`으로 거부한다(fail-closed). 알려진 필드만 새 객체로 다시 만들어 저장한다.
- KV put 실패는 `503`으로 알리고 성공을 주장하지 않는다. `GET` KV 오류도 `503`.

**응답 예시** (`GET /metrics`, 저장된 JSON 그대로)

```json
{
  "updated_at": "2027-01-01T00:50:01+09:00",
  "slot": "night",
  "device": { "battery_pct": 82, "charging": true, "temp_c": 31.5 },
  "worker": { "rss_mb": 45.2, "disk_free_mb": 12345.6, "log_bytes": 4096, "interval_seconds": 900 },
  "queue": { "open": 1, "running": 0, "done": 12, "failed": 2 },
  "flags": { "issue_queue": true, "mini_coder.max_tasks_per_day": 20 },
  "ai": { "provider": "gemini", "configured": true, "groq": true, "openrouter": false },
  "ticker": {
    "morning": { "title": "아침", "news": "…", "schedule": "…", "note": "…" },
    "day": { "title": "낮", "news": "…", "schedule": "…", "note": "…" },
    "evening": { "title": "저녁", "news": "…", "schedule": "…", "note": "…" },
    "night": { "title": "밤", "news": "…", "schedule": "…", "note": "…" }
  },
  "news_status": { "date": "2027-01-01", "issue": 366, "state": "published", "pr": null },
  "gh_status": { "open_prs": 1, "ci_ok": 3, "ci_fail": 0, "ci_pending": 1 }
}
```

KWGT 위젯 수식·Flow 설정은 `tools/s21-worker/docs/kwgt-widget.md` 를 본다.

### 위젯 1탭 원격 업데이트 — `POST /widget/update-apply` · `GET /widget/update-apply/next` (고정 명령)

S26 Ultra 홈 화면 위젯의 “1탭 원격 업데이트” 버튼이 호출하는 **고정 명령** 엔드포인트입니다.
임의 명령·파라미터를 받지 않습니다(본문은 빈 본문 또는 `{}` 뿐). `RESULTS` KV의 단일 키
`s21_update_apply_request` 하나만 쓰며(`list` 0회, 기존 `/metrics` 키 불변), 인증은 두 경로 모두 `RELAY_TOKEN`만 허용합니다.

- `POST`: 대기 요청(`pending: true`)을 TTL 300초로 저장하고 `202`를 돌려줍니다. 마지막 요청(소비 후 포함)로부터
  **60초 쿨다운** 안의 `POST`는 `429 { ok:false, error:"cooldown", retry_after_sec:N }`(+ `Retry-After`)입니다.
- `GET .../next`: S21 폴링용. `pending: true` 인 레코드를 **`pending: false` 로 바꿔 쿨다운 타임스탬프만 남기고**
  TTL(요청 시각 기준 300초, 최소 60초)을 유지한 채 `200`으로 돌려줍니다(at-most-once 소비). 대기 요청이 없으면 `204`.
  소비 뒤에도 남은 쿨다운 안에서는 새 `POST`가 `429`로 막힙니다.
- S21 `widget_update` 모듈(기본 비활성)이 이 경로를 폴링해 대기 요청이 있을 때만 `self_update` apply 경로
  (테스트 통과 후에만 재시작, 실패 시 롤백)를 호출합니다.

### 원격 파일 업로드 (v0.8.0) — `POST /upload` · `GET /file/:id` · `upload_file` 명령

대용량 파일(base64, 최대 **4MB → 약 5.3MB**)을 명령 큐(`queue` 단일 키 JSON 배열)에 넣으면 `/next` 폴링이 매번 큰 배열을 읽고 써서 KV 비용·응답 크기가 급증합니다. 그래서 파일 본문은 **`RESULTS` KV의 별도 임시 키 `file:<file_id>`** 에만 짧은 TTL(기본 600초, 최소 60·최대 600초)로 두고, 큐에는 `upload_file` 명령(`file_id`·`filename`·`mime`만)만 넣습니다.

1. 원격: `POST /upload` `{ filename, mime, data(base64) }` → `201 { ok, file_id, filename, mime, size, ttlSeconds, expiresAt }`
   - Bearer 인증 필수. **본문 상한 약 5.7MB**(4MB 원본 base64 + 여유). 원본 4MB 초과는 `413`.
   - **MIME 화이트리스트**: `image/jpeg`, `image/png`, `image/webp`, `application/pdf`, `text/plain` (소문자·파라미터 제거 후 비교). 그 밖은 `400`.
   - **파일명 정제**: 마지막 경로 조각만 사용(`../../etc/passwd` → `passwd`), 제어문자 제거, `< > : " | ? *` → `_`, 앞뒤 점·공백 제거, 비면 `file`, 확장자를 지키며 120자로 축소. 응답의 `filename`은 정제된 값입니다.
   - base64는 문자 집합·길이(4의 배수)·패딩을 엄격히 검사합니다(잘못된 base64·빈 파일 `400`, 0바이트 `400`).
   - **`file_id`**: 16바이트(128비트) 랜덤의 소문자 16진수 32자리 (`^[a-f0-9]{32}$`) — 충돌·예측 불가.
   - 저장: `RESULTS` KV `file:<file_id>` = `{ file_id, filename, mime, size, data, created_at, expires_at }`, `expirationTtl` = `FILE_TTL_SECONDS`(기본 600). KV put 실패는 `503`(성공을 주장하지 않음).
2. 원격: `POST /cmd` `{ cmd: "upload_file", args: { file_id, filename, mime, selector?, timeout_ms? } }` — `set_file_input`은 같은 동작의 별칭입니다.
   - `file_id` `^[a-f0-9]{32}$` · `filename` 1~255자 · `mime` 화이트리스트 · `selector?` 2,000자 이하 · `timeout_ms?`(`timeoutMs` 별칭) 1,000~30,000 정수(ms, 기본 15,000).
   - `batch` 스텝으로는 넣을 수 없습니다(파일 선택기 콜백을 기다리는 대화형 명령).
3. 기기 앱: `GET /file/:id`(Bearer) → 앱 캐시 `cacheDir/remote_upload/<file_id>/<정제된 이름>`에 저장(MIME·4MB·base64·`file_id` 재검증) → JS로 `selector` 요소(없으면 첫 `input[type=file]`, 숨김 포함) 클릭 → `onShowFileChooser`의 `ValueCallback<Array<Uri>>`에 `Uri.fromFile` 전달. 대기 중인 업로드가 없거나 실패·취소·시간 초과면 `onReceiveValue(null)`로 반드시 해제.
4. `GET /file/:id` → `200 { ok, file_id, filename, mime, size, data }` · **읽은 뒤 즉시 키 삭제** · 없거나 만료·이미 소비된 파일은 `404 { ok:false, error:"not_found", hint }`.

**단발 조회의 한계(정직하게)**: Cloudflare KV에는 원자적 pop/CAS가 없습니다. 같은 아이솔레이트 안의 동시 요청은 `claimedFiles`(KV 읽기 전 동기 표시)로 막아 **하나만 200, 나머지는 KV 호출 0회로 404**가 됩니다. 다만 서로 다른 아이솔레이트가 정확히 동시에 같은 키를 읽는 창은 이론상 남습니다(128비트 랜덤 id·600초 TTL·Bearer 인증으로 완화). 소비에 성공하지 못한 경로 — 첫 `kvGet`이 `null`(최종일관성 지연), 깨진 값·만료, 조회·삭제 예외 — 에서는 **반드시 claim을 풀어** 다음 `GET /file/:id`가 다시 KV를 조회할 수 있게 합니다(삭제가 실패하면 파일을 내려보내지 않고 claim을 풀어 `503`). 성공 뒤에는 claim을 남겨 같은 아이솔레이트의 재조회를 KV 호출 0회로 404 처리합니다.
**KV 최종일관성**: 업로드 직후 기기가 곧바로 `GET /file/:id`를 하면 다른 아이솔레이트의 지연으로 잠시 404가 보일 수 있습니다(기존 결과 반영 실측 45~105초). 앱은 404를 백오프 **1·2·4·8·10·10·10초(총 45초, 최대 8회 시도)** 로 확인하고, Worker는 첫 `get`이 `null`이면 claim을 풀기 때문에 다음 조회가 다시 KV를 읽습니다. 다운로드 상한은 60초(45초 + 마지막 요청 여유 15초)이고, 이어지는 파일 선택기 대기(최대 30초)까지 90초로 명령 TTL 120초 안입니다.
**비용**: 업로드 1건 = `put` 1 + `get` 1 + `delete` 1 (TTL 만료 삭제 별도). `list` 0회. 명령 큐는 일반 명령과 같은 크기(`file_id`만).

### `GET /status` (v0.7.0) — “Worker가 마지막으로 관측한 상태”

`state` 명령(WebView 응답을 기다림)과 달리 **WebView를 조회하지 않고, 명령 큐를 기다리지도 않습니다.**
Bearer 토큰은 다른 경로와 같은 `timingSafeEqual` 인증을 거칩니다(틀리면 `401`). 예:

```json
{
  "ok": true,
  "service": "kkabi-remote-web-relay",
  "time": 1734830000000,
  "volatile": true,
  "observationSource": "isolate_memory",
  "observed": true,
  "alive": true,
  "health": "ONLINE",
  "lastPollAt": 1734829992000,
  "lastCommandAt": 1734829990000,
  "lastCommandFinishedAt": 1734829998000,
  "lastErrorAt": null,
  "mode": "idle",
  "queueLen": 0,
  "process": "RUNNING",
  "poll": "IDLE",
  "webview": "READY",
  "screen": "VISIBLE",
  "ageMs": 8000,
  "kvEstimate": { "get": 120, "put": 32, "delete": 8, "list": 0, "since": 1734825600000 }
}
```

| 필드 | 뜻 |
| --- | --- |
| `volatile` / `observationSource` | 항상 `true` / `"isolate_memory"` — 이 값은 아이솔레이트 메모리 관측이라 휘발성이며 절대 보장이 아니다 |
| `observed` | 이 아이솔레이트가 `/next`·`/result`를 한 번이라도 관측했는가 (재시작 직후 `false`, `lastPollAt: null`) |
| `alive` | `health !== "OFFLINE"` 즉 마지막 폴링이 30초 이내 (실제 생존 보장 아님) |
| `health` | `lastPollAt` 기준: `<10초` `ONLINE` · `10~30초` `STALE` · `>30초` `OFFLINE` (`null`이면 `OFFLINE`) |
| `lastPollAt` | 마지막 `GET /next` 폴링 시각(Worker 시계 epoch ms) |
| `lastCommandAt` | 마지막으로 기기에 명령을 건넨(`/next` 200) 시각 = 응답 `command.pickedUpAt` |
| `lastCommandFinishedAt` | 마지막 `POST /result` 수신 시각 |
| `lastErrorAt` | 마지막 실패 결과(`ok:false`) 수신 시각 |
| `mode` | 마지막 관측 모드 `active` / `idle` / `null` — 앱 힌트(`?mode=`) > 명령 수신 > 폴링 간격(0.2~2.5초면 active) 순 |
| `queueLen` | 실행 가능한(만료되지 않은) 대기 명령 수 — 메모리가 비었을 때만 `queue` 키를 읽기 전용 1회 get |
| `process` | `RUNNING` / `STOPPED` / `UNKNOWN` (앱이 보내지 않으면 `UNKNOWN`) |
| `poll` | `ACTIVE` / `IDLE` / `STALLED` / `UNKNOWN` |
| `webview` | `READY` / `LOADING` / `HUNG` / `UNKNOWN` |
| `screen` | `VISIBLE` / `BLACK_OVERLAY` / `OFF` / `UNKNOWN` |
| `ageMs` | `now - lastPollAt` (없으면 `null`) |
| `kvEstimate` | 이 아이솔레이트가 시작(`since`) 뒤 시도한 KV 호출 수(`get`/`put`/`delete`/`list`) — 메모리 기반 추정이라 KV에 저장하지 않음. 여러 아이솔레이트 합산 일일 총량이 아니다 |

- **KV 쓰기 0회**: 관측 상태(`lastPollAt`·`queueLen`·모드·heartbeat·ACK)는 어떤 경로에서도 KV에 쓰지 않습니다.
  `/next`는 `queue` get 1회뿐이고, `/status`는 메모리에 있으면 get 0회·아니면 `queue` read-only get 1회뿐입니다.
- **휘발성**: 아이솔레이트가 교체·재시작되면 메모리가 비어 `observed:false`·`OFFLINE`으로 보일 수 있습니다.
  실제로는 다른 아이솔레이트가 폴링 중일 수 있으니 `health`가 `OFFLINE`이어도 곧 앱이 살아 있다고 단정하지 말고,
  필요하면 명령으로 확인하세요. 정확한 화면·WebView 상태는 `state` 명령입니다.
- **기기 상태 선택 필드**: 앱(v0.7.0+)이 `/next` 쿼리(`?process=RUNNING&poll=ACTIVE&webview=READY&screen=VISIBLE`)나
  `X-Relay-Process`·`X-Relay-Poll`·`X-Relay-Webview`·`X-Relay-Screen` 헤더, 또는 `/result` 본문 최상위 필드로 보내면
  정해진 열거형 값만 받아 기억합니다. 모르는 값·잘못된 타입은 무시하므로 보내지 않는 기존 앱(v0.6.0 이하)은 `UNKNOWN`입니다.

### 토큰 절약 옵트인 응답 (PR-T1, 2026-12-25) — `?compact=1` · `?maxChars=` · `ETag/304` · `?sinceHash=`

AI 에이전트가 `GET /status`·`GET /result/:id`를 반복 조회할 때 JSON 전체(긴 `observationNote`·HTML/DOM 덤프·stack trace·
screenshot base64)가 매번 컨텍스트로 들어가 토큰을 낭비하는 문제를 줄입니다. **전부 opt-in**이며 쿼리 파라미터도
`If-None-Match` 헤더도 없는 기본 호출은 기존 응답 형식·헤더·상태 코드를 **100% 그대로** 유지합니다(ETag 헤더도 붙이지 않음).

**실제 라우트 대조**: 이 Worker에 존재하는 라우트는 `POST /cmd`·`GET /next`·`POST /result`·`GET /result/:id`·
`POST /upload`·`GET /file/:id`·`GET /status`·`GET /health`·`GET /` 뿐입니다. 별도 `/state`·`/eval`·`/logs` 라우트는 없습니다.
`eval`은 명령 종류(`cmd: "eval"`, batch 스텝 `type: "eval"`)이고, 그 결과는 `GET /result/:id`로 조회하므로
**`eval` 결과(또는 eval 스텝이 든 batch 결과)는 ETag/304/sinceHash/캐싱에서 제외**합니다(축소 조회 `compact=1`만 허용).

| 옵트인 | 동작 |
| --- | --- |
| `?compact=1` | `GET /status`: `service`·`time`·`observationNote`·`kvEstimate` 생략 + `{ textSnippet, truncated, fullBytes, omittedFields }` 추가. `GET /result/:id`: 문자열 필드를 필드 단위로 안전 절단·비밀값 마스킹. **`state` 결과 `data.ringLog`(Android `RingLog` 최대 200건×160자 — 실측 병목 1위 90.1%)는 통째로 제외**하고 `ringLogCount`(건수)만 남김. **screenshot `data.base64` 같은 base64 필드는 `"[omitted]"` placeholder**로 바꾸고 `screenshotBytes`(디코드 원본 바이트 합)·`base64Chars`(base64 문자 수) 를 메타로 남김. **HTML/DOM·stack 필드(및 `eval` 이 임의 키에 실은 긴 HTML)는 `"[omitted]"` placeholder** + `htmlToText` 단서를 `textSnippet` 에 반영. 원본 `data` 키 구조(객체·배열)는 유지. |
| `?maxChars=800\|1200\|2000` | 코드포인트(서로게이트 페어) 단위 절단 상한. 기본 **1000**, **100~4000 클램프**(`maxChars=50`→100, `999999`→4000, 정수 아님→1000). `maxChars=100` 지원. `compact=1` 없이 단독으로는 아무 일도 하지 않습니다. |
| `ETag` / `If-None-Match` | 응답 본문의 **결정적 정규화 JSON**(키 정렬)의 SHA-256 → `ETag: "sha256:<64hex>"`. `/status` 해시는 비결정적 필드 `time`·`ageMs`·`lastPollAt`·`kvEstimate` 제외(기기 `/next` 폴링으로 `lastPollAt` 이 매번 바뀌어도 내용이 같으면 해시 불변; 의미 있는 `health`·`alive`·`mode`·`queueLen` 등은 포함). `If-None-Match` 일치(`W/`·목록·`*`·접두사 허용) 시 **`304 Not Modified`(본문 0바이트)**. |
| `?sinceHash=<hex>` | 헤더를 못 쓰는 환경용 fallback. 현재 해시와 같으면 `200 { "ok": true, "unchanged": true, "hash": "<64hex>" }`(~102 B)만 반환. 다르면 정상 응답(`compact=1`이면 compact, ETag 헤더 포함). 64자리 hex가 아닌 값은 무시. |

- **ETag 헤더가 붙는 때**: opt-in 요청(`compact=1`·`sinceHash`·`If-None-Match` 중 하나라도 있을 때). 기본 호출은 헤더까지 기존과 같게 두려고 ETag를 붙이지 않으므로,
  에이전트는 첫 조회를 `?compact=1`로 해서 응답의 `ETag`를 받아 다음 조회의 `If-None-Match`·`sinceHash`에 씁니다.
  ETag는 compact·full 어느 형태로 조회해도 같은 리소스 상태 해시입니다.
- **비밀값 마스킹(compact 응답 전용)**: 문자열에서 `Authorization`/`Bearer`/`Basic`·`Cookie`/`Set-Cookie`·JWT(`eyJ…`)·
  `ghp_…`·`github_pat_…`·`sk-…`/`sk_live_…`·`AKIA…`·`AIza…`·`xox…`·`api_key=`·`relay_token=`·`worker_secret=`·`token=`·
  `password=` 같은 패턴을 `***`로 가립니다(값 이름이 `api_key`·`token`·`password`·`cookie`·`authorization` 등인 필드는 통째로 `***`).
  마스킹은 절단보다 먼저 해서 잘린 토큰 조각도 남기지 않으며, 원본 저장 값과 기본 응답은 바뀌지 않습니다.
- **`eval` 결과 제외**: `cmd: "eval"` 또는 `data` 배열에 `type: "eval"` 스텝이 있는 결과는 ETag 미발급·`If-None-Match` 무시(304 미응답)·
  `sinceHash` 무시(unchanged 미반환). `compact=1` 축소는 허용합니다.
  PR-T2 — 앱이 `summary`/`compact` 로 압축한 batch 결과(`data = { …, steps: [{ index, op, ok, … }] }`)도 `steps[].op == "eval"` 을
  `resultContainsEval` 이 보므로 eval 스텝이 든 결과는 ETag/304/sinceHash 에서 제외됩니다.
- **크기 참고(실측, 합성 fixture)**: screenshot raw 80,000 B/base64 106,668 chars → 106,819 B → **351 B(304배)**, `state`+`ringLog` 200건 52,562 B → **877 B(60배)**, batch 5스텝(ringLog 포함) 53,021 B → 1,282 B(41배), batch 5스텝(screenshot 포함) 107,282 B → 817 B(131배), HTML+stack 30 KB → 5.6 KB, `/status` 898 B → 520 B(57.9%), 304 본문 0 B, unchanged 102 B. `ringLog` 0건처럼 원래 작은 결과는 `textSnippet`·`fullBytes` 메타데이터 때문에 원본보다 조금 클 수 있습니다(실측 +82~+164 B).
- **롤백**: 이 기능은 `worker/src/compact.ts` 추가 + `worker/src/index.ts`의 `withTokenSaver` 배선뿐이라 `git revert <PR-T1 merge commit>` 또는 `index.ts`에서
  `withTokenSaver` 호출을 `json(...)`로 되돌리면 즉시 사라집니다(저장 데이터·KV 구조 변경 없음).

#### AI 에이전트 호출 순서 (문서 규칙)

`compact=1` → `If-None-Match`(이전 `ETag`) → `304`면 종료 → `sinceHash` → `unchanged=true`면 종료 → 변경 시 compact 확인 →
필요 시 `maxChars`/full 조회 → 오류 또는 실제 분석이 필요할 때만 DOM/log/screenshot 확대.

**AI 에이전트 호출 규칙 5줄**
1. 상태 확인은 `compact=1`부터 시작한다.
2. 변경 여부를 `ETag/304` 또는 `sinceHash`로 먼저 확인한다.
3. `304` 또는 `unchanged=true`이면 추가 호출하지 않는다.
4. 정상 상태에서는 full DOM/log/screenshot을 요청하지 않는다.
5. 오류 또는 실제 분석 필요 시에만 상세 데이터를 단계적으로 요청한다.

```bash
# 1) 첫 조회 — compact + ETag 받기
curl -sH "Authorization: Bearer $TOKEN" "$RELAY/status?compact=1" -D -
# ETag: "sha256:<hex>"
# 2) 변화 없으면 304 (본문 0바이트)
curl -sH "Authorization: Bearer $TOKEN" -H 'If-None-Match: "sha256:<hex>"' "$RELAY/result/<id>?compact=1" -D -
# 헤더를 못 쓰면 sinceHash — 같으면 { ok:true, unchanged:true, hash }
curl -sH "Authorization: Bearer $TOKEN" "$RELAY/result/<id>?compact=1&sinceHash=<hex>"
```

### batch 토큰 절약 옵트인 (PR-T2, 2026-12-25) — `screenshotOnErrorOnly` · `summary` · `compact`

`batch` 실제 실행은 Worker 가 아니라 Android `WebCommandRunner.batch()` 에서 합니다. Worker `validateBatchArgs` 는
새 선택 불리언 3종을 **타입 검증만** 하고(`true`/`false`/미지정 통과, `"yes"`·`1`·`{}`·`[]`·`null` 은 400
`batch의 <이름>는 true/false여야 합니다`), 실행·압축은 앱이 합니다. **전부 opt-in**이라 옵션 없는 기존 batch 요청·
기본 결과 `data` 배열(`[{ index, type, ok, durationMs, value, error }]`)은 **100% 그대로**입니다.

| 인자 | 기본 | 동작 |
| --- | --- | --- |
| `screenshotOnErrorOnly` | `false` | `true` 면 batch 안 `screenshot` 스텝을 **앞선 스텝이 하나라도 실패했을 때만** 실제 캡처·인코딩합니다. 아직 실패가 없으면 촬영/base64 없이 `value = { skipped: true, reason: "screenshotOnErrorOnly" }` 메타만 남기고(스킵으로 셈) 다음 스텝으로 갑니다. 5/5 성공 batch → screenshot 촬영 0회·base64 0 chars, 4/5 실패 batch → 실패 뒤 `screenshot` 스텝 1회만 촬영. `false`/미지정 → 기존처럼 항상 촬영. |
| `summary` / `compact` | `false` | 어느 쪽이든 켜면 batch 결과 `data` 를 스텝별 원본 `value`(특히 `ringLog`·긴 HTML/텍스트·`base64`) 대신 짧은 요약으로 압축: `{ ok, stepCount, passedCount, failedCount, failedStepIndex, summary, steps[] }`. `steps[]` 항목은 `{ index, op, ok, durationMs }` + 성공 스텝의 짧은 스칼라 `detail`(≤120자, `eval` 결과 등)·skipIf 스킵은 `skipped: true`·실패 스텝은 비밀값을 가린 짧은 `error`(≤160자). `summary` 는 전부 성공 시 `"5/5 done"`, 실패 시 `"4/5 done · 1 failed (step 4 click): <error>"`. `failedStepIndex` 는 첫 실패 스텝의 0부터 시작하는 `index`(없으면 `null`). |

- **Before/After 실측(합성 fixture, Android `ResultPayload.encode` JSON 기준)**:
  - 5/5 성공 [`open`,`wait`,`click`,`eval`,`state`(ringLog 200건)]: 기본 **41,895 chars / 102,337 B** → `summary:true` **457 chars / 485 B**(91배 절감).
  - 5/5 성공 [`open`,`wait`,`click`,`eval`,`screenshot`(raw 118,502 B → base64 158,004 chars)]: 기본 촬영 1회·**158,612 chars / 158,640 B** → `screenshotOnErrorOnly:true`+`summary:true` 촬영 **0회**·base64 **0 chars**·**477 chars / 505 B**. (`summary` 없이 `screenshotOnErrorOnly:true` 만 → 589 chars / 617 B)
  - 4/5 실패(3번째 `click` 실패, `stopOnError:false`): 기본 촬영 1회 158,659 chars → `screenshotOnErrorOnly:true`+`summary:true` 촬영 1회·base64 생략 **574 chars / 675 B**. (`screenshot` 스텝이 실패보다 앞이면 촬영 0회)
  - 긴 HTML+ringLog 200건+screenshot base64 혼합 5스텝: **279,966 chars / 348,400 B** → **527 chars / 568 B**.
  - 실사용 평균은 기기 측 실측 로그가 없어 **추정 불가**(위 수치는 합성 fixture 실측).
- **보안**: 요약의 `error`·`summary`·`detail` 은 `RingLog.sanitize` 로 `Bearer`·`Basic`·`token`·`api_key`·`password`·`cookie`·`session` 같은
  비밀값 패턴을 먼저 `***` 로 가린 뒤 자릅니다. 원본 `error`·기본 응답·저장 값은 바뀌지 않고, 새 디버그 출력·로그·저장소는 없습니다.
- **호환**: compact batch 결과 `data` 는 객체(`steps[]` 에 `op`)라 PR-T1 `compactResult` 가 그대로 다루고(스칼라 요약은 `textSnippet`),
  `resultContainsEval` 이 `data.steps[].op == "eval"` 도 판별해 eval 스텝이 든 결과는 ETag/304/sinceHash 에서 제외합니다.
- **롤백**: `git revert <PR-T2 merge commit>` — Worker 는 `worker/src/commands.ts` 검증 3줄·`worker/src/compact.ts` eval 판별 보강뿐이고,
  Android 는 옵션 미지정 시 기존 코드 경로 그대로라 되돌리면 저장 데이터·프로토콜 변경 없이 즉시 사라집니다.

### 명령 22종 (v0.4.0 11종 + v0.5.0 토렌트 5종 + v0.6.0 `batch`·`light_mode` + v0.7.0 `tap_selector`·`oled` + v0.8.0 `upload_file`·`set_file_input`)

| 명령 | 인자 | 앱이 하는 일 |
| --- | --- | --- |
| `open` | `url` (https 필수) | WebView로 이동, `onPageFinished`(최대 15초) 뒤 `{ url, title }` |
| `click` | `selector` 또는 `x`,`y` | CSS 요소 JS 클릭 또는 좌표 `MotionEvent` 전달 |
| `type` | `selector`, `text`, `submit?`, `clear?` | 칸에 글자 입력(`input`·`change` 이벤트), `submit:true`면 Enter·폼 제출. 결과는 `{tag,length,submitted}`(입력값 미반환) |
| `scroll` | `selector` 또는 `x`,`y`, `behavior?` | 요소를 화면 가운데로 또는 좌표로 문서 스크롤. 결과 `{x,y,height?}` |
| `eval` | `js` | `evaluateJavascript` 실행 결과(직렬화 가능 값) |
| `state` | — | `{ url, title, video: { currentTime, duration, paused, readyState }, serviceRunning, screenAwake, standby, activityVisible, mode, pollIntervalMillis, activeUntil, lightMode }` |
| `screenshot` | — | WebView 캡처 → 최대 1080px → JPEG 품질 60 → base64. 민감 화면이면 거부 |
| `sleep` | `standby?`(기본 `true`) | 화면 꺼짐 방지 OFF·밝기 원복. `standby`면 30초 폴링으로 내려가되 서비스는 계속(`wake` 수신 가능) |
| `wake` | — | 화면 꺼짐 방지 ON + 활성(동적 0.75~7초) 폴링 복귀 |
| `standby` | — | 화면 설정 유지, 30초 폴링 |
| `resume` | — | 화면 설정 유지, 활성(동적 0.75~7초) 폴링 |
| `batch` | `steps[]`(1~30), `stopOnError?`(기본 `true`), `timeoutMs?`(≤30,000), 선택(PR-T2): `screenshotOnErrorOnly?`·`summary?`·`compact?`(불리언, 기본 `false`) | 여러 스텝을 폰 안에서 순차 실행(스텝 `type`: `open`·`wait`·`click`·`type`·`scroll`·`eval`·`state`·`screenshot`·`sleep`·`wake`·`standby`·`resume`·`light_mode`). 스텝은 평평한 인자 또는 `args` 객체. 기본 결과 `data`는 단일 JSON 배열 `[{ index, type, ok, durationMs, value, error }]`. PR-T2 opt-in 시 `summary`/`compact` → `data`가 `{ ok, stepCount, passedCount, failedCount, failedStepIndex, summary, steps[] }` 요약, `screenshotOnErrorOnly:true` → 앞선 스텝 실패 전에는 `screenshot` 스텝을 촬영 없이 `{ skipped: true, reason: "screenshotOnErrorOnly" }`로 기록 |
| `light_mode` | `enabled`(true/false) | 경량 모드 — `blockNetworkImage` 토글·저장. 결과 `{ lightMode, blockNetworkImage }` |
| `torrent_add` | `uri`(마그넷 또는 `https://….torrent`), `name?` | **(PR A: 계약만 — 실행은 PR B `v0.5.0`)** 마그넷 v1/v2·HTTPS `.torrent` URL 검증 후 큐에 저장 |
| `torrent_status` | `id?` | **(PR A: 계약만)** 요약 + `tasks[]` 조회(파일 이름·마그넷·트래커·passkey 없음) |
| `torrent_pause` | `id` | **(PR A: 계약만)** 작업 일시정지 |
| `torrent_resume` | `id` | **(PR A: 계약만)** 작업 재개 |
| `torrent_remove` | `id`, `deleteFiles?`(기본 `false`) | **(PR A: 계약만)** 작업 제거(기본 파일 보존) |
| `upload_file` (별칭 `set_file_input`) | `file_id`, `filename`, `mime`, `selector?`, `timeout_ms?` | `GET /file/:id`로 파일을 한 번 받아 앱 캐시에 저장하고 JS로 `selector` 요소(없으면 첫 `input[type=file]`)를 클릭해 `onShowFileChooser` 콜백에 파일 Uri 전달. 실패·취소·시간 초과 시 `onReceiveValue(null)` 해제·임시 파일 삭제. 결과 `{ file_id, filename, mime, size, attached:true }` |

`open`의 `url`은 `https://`만 받습니다(앱도 같은 검사를 한 번 더 합니다).
`type`의 `text`는 10,000자, `scroll` 좌표는 0~1,000,000 범위이고 `behavior`는 `instant`·`smooth`·`auto`만 받습니다.
`batch`는 스텝 최대 30개, `stopOnError`는 불리언(기본 true), `timeoutMs`는 양수(앱이 30,000ms로 클램프), `wait.ms`는 0~30,000입니다. 중첩 `batch`와 토렌트 명령은 스텝으로 넣을 수 없습니다.
v0.7.0 추가(모두 선택, 하위호환): `POST /cmd`의 `id` 대신 `commandId` 별칭, `issuedAt`(≥0 epoch ms·발급 시각),
`expiresAt`(지금보다 뒤 epoch ms — 지나면 기기에 넘기지 않고 `EXPIRED`로 건너뛰며 큐에서 정리), `attempt`(1~100 정수).
큐 응답에는 Worker가 건넨 시각 `pickedUpAt`이 더해지고, 결과에는 앱이 보낸 `issuedAt`/`pickedUpAt`/`executedAt`/`reportedAt`
숫자를 그대로 보존해 `GET /result/:id`로 돌려줍니다(대기·실행·네트워크 지연을 한 번에 구분). `GET /result/:id` 404에는
`Retry-After: 1`과 `hint`(KV 최종일관성으로 잠시 안 보일 수 있으니 잠시 뒤 재조회)가 붙고, 성공 응답에는 `x-result-source`가 붙습니다.
토렌트 명령은 `uri`가 마그넷(`/^magnet:\?/i`, 4096자 이하, 공백·제어문자 불가, `xt=urn:btih:` 40 hex 또는 32 base32 또는 `xt=urn:btmh:1220` 64 hex 필수)이거나 HTTPS `.torrent` URL(2048자 이하, `https://`만, userinfo 불가, 경로가 `.torrent`로 끝남)이어야 합니다. 작업 `id`는 `^[a-f0-9]{12}$`, `deleteFiles`는 불리언만 받고 `name`은 제어문자 제거·trim 뒤 1~120자입니다.
v0.8.0 `upload_file`(별칭 `set_file_input`)은 `file_id` `^[a-f0-9]{32}$`, `filename` 1~255자, `mime` 화이트리스트(`image/jpeg`·`image/png`·`image/webp`·`application/pdf`·`text/plain`), `selector?` 2,000자 이하, `timeout_ms?`(또는 `timeoutMs`) 1,000~30,000 정수(ms)만 받습니다.
허용 목록에 없는 명령, 인자 누락·타입 오류는 `400`으로 거부하고 큐에 넣지 않습니다.

> **큐 상한 32건**: 대기 명령이 32건(만료분 제외)에 이르면 `POST /cmd`가 `429 명령 큐가 가득 찼습니다`로 거부합니다.
> 앱이 30초 저전력 대기 중일 때도 큐가 무한정 불어나지 않게 막는 상한입니다.

> **`sleep`은 정지가 아닙니다.** 서비스를 내리는 것은 앱 알림의 `중지`뿐입니다. `sleep`·`standby`는
> 폴링 주기만 30초로 늘어나므로 `wake`·`resume` 명령이 그대로 도착합니다. 같은 이유로 `state` 응답의
> `serviceRunning`이 `true`인데 `standby`도 `true`일 수 있습니다.

## 처음 배포

```bash
cd worker
npm install

# 1) KV 네임스페이스 2개를 만들고 나온 id를 wrangler.toml에 채운다
npx wrangler kv namespace create CMDQ
npx wrangler kv namespace create RESULTS

# 2) 토큰을 secret으로 넣는다(파일·git에 남기지 않는다)
#    아래 명령이 물어보면 토큰을 붙여 넣는다. 생성은 예: openssl rand -base64 32
npx wrangler secret put RELAY_TOKEN

# 3) 배포
npx wrangler deploy
#    → https://kkabi-remote-web-relay.<계정>.workers.dev
```

배포 후 확인:

```bash
TOKEN='<위에서 넣은 토큰>'
BASE='https://kkabi-remote-web-relay.<계정>.workers.dev'

curl -s -o /dev/null -w '%{http_code}\n' "$BASE/health"                    # 401 (토큰 없음)
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/health"                   # {"ok":true,...}
curl -s -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
     -d '{"cmd":"state","id":"smoke-1"}' "$BASE/cmd"                       # 202
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/next"                     # {"command":{...}}
```

## 앱에 넣기

안드로이드 앱 → 상단 **릴레이 설정** → Worker 주소(`https://…workers.dev`)와 토큰을 붙여 넣고 저장.
토큰은 Android Keystore 기반 `EncryptedSharedPreferences`에만 저장되고, 화면에는 `설정됨/미설정`만 표시됩니다.

## 토큰 재발급(유출 의심 시)

```bash
npx wrangler secret put RELAY_TOKEN      # 새 값 입력 → 즉시 이전 토큰은 401
```

그다음 앱 설정에서 토큰만 새 값으로 바꿔 저장합니다(URL은 그대로).
여러 기기를 쓰는 경우에도 같은 방식으로 한 번에 교체됩니다.

## 로컬 개발

```bash
cp .dev.vars.example .dev.vars     # RELAY_TOKEN=... (git에 커밋되지 않음)
npx wrangler dev --local           # KV는 로컬 미니플레어로 대체됨
```

## 테스트

```bash
npm test          # node --test — KV를 메모리로 흉내 내 fetch 핸들러를 그대로 검증 (Node 22.18+)
npm run typecheck # tsc --noEmit (src + test)
```

v0.8.0 업로드 테스트 포함 — **100개**(기준 87 + 신규 13): 파일명 정제·MIME 화이트리스트·base64 크기/형식, `POST /upload` 201·검증 400/413·토큰 401·저장 실패 503·TTL 60~600 클램프, `GET /file/:id` 단발 소비(두 번째 404·delete 1회·list 0회)·동시 소비 경합(하나만 200)·만료/형식/405, `upload_file`·`set_file_input` 인자 검증과 큐 저장(본문 없이 `file_id`만), `/upload → /cmd → /next → /file → /result` 왕복.
v0.9.0 DO 1단계 테스트 추가 — **147개**(기존 123 + 신규 24, `test/do-backend.test.ts`): `node:sqlite` 어댑터로 `CommandQueueDO` 내부 op 전수(마이그레이션 v1·v2·v3, enqueue/next 왕복·FIFO·중복 id·dedupe_key·큐 상한 32·만료·lease 회수 3회→failed·upload 95초 lease·apply-result·getCommand·pause/resume·동시 claim 1건), **빈 폴링 행 쓰기 0회**, `DOCommandBackend`(결과 KV 유지·관측 isolate memory·pause/resume), factory 옵트인 게이트(기본 KV·바인딩 없음·허용 목록 밖), Worker 통합(`/cmd`→DO→`/next` 1회→`/result`→`/result/:id`→`/status`→`/health`, 중복·409·404·`/upload`·`/file/:id`)와 **KV 즉시 롤백**.
PR-T1 토큰 절약 테스트 추가 — **179개**(기존 147 + 신규 32, `test/token-saver.test.ts`): 기본 호출 하위 호환(필드·헤더 그대로, ETag 없음), `compact=1` 축소·Before/After 바이트 실측(screenshot base64 160,000 B → 342 B = 1/10 이상 절감, `state`+`ringLog` 200건 43 KB → 407 B, HTML+stack 30 KB → 5.6 KB), `maxChars=100`(ASCII·한글·日本語·中文·emoji 서로게이트 페어 경계·긴 문자열·빈 문자열·null·클램프), `ETag` 결정론(`time`·`ageMs`·`lastPollAt`·`kvEstimate` 제외 — `/next` 폴링 후에도 같은 ETag)·`If-None-Match`→`304`(본문 0바이트)·`sinceHash` unchanged/changed, **eval 결과(및 eval 스텝이 든 batch) 304/캐싱 금지**, synthetic secret masking(API key·Bearer·Cookie·Authorization·Worker secret·PAT·JWT), compact/304/unchanged 의 KV 호출 추가 0.
PR-T2 batch 토큰 절약 테스트 추가 — **191개**(기존 179 + 신규 12, `test/batch-token-saver.test.ts`): `validateBatchArgs` 의 `screenshotOnErrorOnly`·`summary`·`compact` true/false/미지정 통과·비-불리언("yes"·1·0·{}·[]·null) 400 거부, `POST /cmd` 202·`/next` 전달·기존 batch 요청 그대로, 압축 batch 결과(`data.steps[]`)의 `compactResult`·`resultContainsEval`(eval 스텝 제외 — ETag 없음·304 미응답·sinceHash 무시, eval 없으면 ETag·304 정상), 압축 결과 secret masking, Before/After 크기(1/50 이하) 실측.

테스트가 확인하는 것: 토큰 없음/오류/형식 오류 `401`, `RELAY_TOKEN` 미설정 시 전면 차단,
명령 검증(허용 목록 22종·인자·https·`type`/`scroll`/전원 제어·`batch` 스텝/상한·`light_mode`·토렌트 마그넷 v1/v2 및 HTTPS `.torrent` URL·id·`deleteFiles`·`upload_file`),
큐 상한 32건과 만료분 제외(`429`), TTL 120초, FIFO 순서(같은 `at`은 `id` 순), 한 번 꺼낸 명령 재배달 방지,
만료·깨진 항목 정리, 결과 저장·조회·404, 결과 메모리 캐시(두 번째 조회 KV get 0회)·중복 저장 해시 스킵, 메서드/경로 오류, 큰 본문 `413`,
그리고 **KV `list` 호출 0회 / 빈 큐 폴링의 쓰기 0회**(메모리 KV에 `list`를 아예 두지 않아 호출되면 즉시 실패).
v0.7.0 테스트 추가: `GET /status` 인증·메서드·관측 전 기본값·`health` 경계(`ONLINE`/`STALE`/`OFFLINE`)·
`mode` 추정과 `?mode=` 힌트·`lastCommandAt`/`lastCommandFinishedAt`/`lastErrorAt`·`queueLen`(만료 항목 제외) ·
기기 상태 열거형 통과/무시·`kvEstimate` 상대 증가·**폴링 1시간+모드 전이에도 KV put 0회**·
`commandId`·`issuedAt`·`expiresAt`·`attempt` 검증/만료 `EXPIRED` 스킵/`pickedUpAt`·결과 타임스탬프 보존·
404의 `Retry-After`·`hint` 및 `x-result-source`·**`batch` 명령 1건·결과 1회 put(중복 전송 put 0회)** — v0.7.0에서 78개(+v0.7.1 6개·v0.8.0 13개 = 100개).

## KV 연산 수 (무료 플랜: 읽기 100,000/일 · 쓰기 1,000/일 · 삭제 1,000/일 · `list` 1,000/일)

- **`list` 0회** — 큐 단일 키 `get`, 상태·하트비트 저장 없음(`/health`·`/status`는 KV 무저장).
- **읽기**: 유휴 7초 폴링 = 하루 12,343회(고정 3초 28,800회의 약 43%). 명령마다 30초 유예 창(0.75초 간격, 약 40회/명령)이 열립니다. 하루 100명령 ≈ 16,000회/일(한도의 16%). `GET /result/:id`는 메모리+Cache API 300초 캐시로 반복 조회 KV `get` 0회.
- **쓰기**: 명령 1건당 큐 put 1(넣기) + put 1 또는 delete 1(꺼내기) + 결과 put 1 = 최대 3회. `batch` 4스텝 묶음 = 명령 1건 → **약 1/4**. 하루 100 batch(큐가 매번 비는 흐름) ≈ put 200 + delete 100. 같은 결과 재전송은 해시 비교로 put 0회.
- **원격 파일 업로드(v0.8.0)**: 업로드 1건 = `POST /upload` put 1(`file:<id>`, TTL 600초) + `GET /file/:id` get 1 + delete 1. 명령·결과는 일반 명령과 같고 큐에는 `file_id`만 들어갑니다. 삭제 실패·미소비 파일은 KV TTL(최대 600초)로 자동 만료됩니다. `list`는 0회.

### v0.7.0 전·후 비교 — `/status`가 KV 사용량을 늘리지 않는다

| 경로 | v0.6.0 | v0.7.0 |
| --- | --- | --- |
| `GET /next` (폴링 1회) | `queue` get 1 (빈 큐면 끝) | 동일 — 관측은 메모리만, get/put/delete **추가 0** |
| `GET /status` | 없음 | 메모리 관측 있으면 **get 0·put 0** / 메모리 빈 아이솔레이트면 `queue` read-only get 1·put 0 |
| 관측 상태 저장(heartbeat 등) | 없음 | **0회** — `lastPollAt`·`queueLen`·모드·ACK를 KV에 쓰지 않음 |
| `POST /cmd` | get 1 + put 1 | 동일 |
| `GET /next` (명령 꺼냄) | put 1 또는 delete 1 | 동일 |
| `POST /result` | put 1 (같은 내용 재전송 put 0) | 동일 — `batch` 스텝 수와 무관한 1회 |
| `batch` 4스텝 흐름 | put 1(명령) + delete 1 + put 1(결과) | 동일 — 결과는 스텝 배열 1개로 put 1회, 중복 전송 0회 |
| 무료 put 한도 대비(하루 100 batch) | put 200 + delete 100 | 동일(추가 put 0) |

- **왜 상태를 KV에 안 쓰나**: `/next`는 유휴 7초만 해도 12,343회/일이라 매 폴링 쓰기는 물론 60초 스로틀만 해도
  86,400/60 = **1,440 put/일**로 무료 한도(1,000)를 넘습니다. 그래서 `lastPollAt`·`queueLen`·heartbeat·ACK는
  아이솔레이트 메모리에만 두고, 응답에 `volatile: true`·`observationSource: "isolate_memory"`로 휘발성임을 밝힙니다.
- **안 A(현재) vs 안 B(SQLite Durable Objects)**: 안 A는 기존 KV·API·배포를 그대로 두고 Worker 메모리로 관측을 처리해
  변경이 최소이며 KV put 추가 0·비용 0입니다(단, 아이솔레이트 교체 시 `observed:false`로 비어 보임).
  안 B는 DO+SQLite로 관측·큐 상태를 영속화해 `/status`가 아이솔레이트와 무관하게 일관되지만, 새 바인딩·마이그레이션·
  요금·한도·배포 절차를 따로 검증해야 하므로 이 PR 범위에서는 안 A를 택하고 후속 과제로 남깁니다.

## 중복 실행 방지에 대해 (정직한 한계)

KV에는 원자적 pop/CAS가 없습니다. `/next`는 `queue` 키를 읽어 첫 항목을 떼고 남은 배열을
다시 쓰는(read-modify-write) 방식이라, 두 폴러가 동시에 같은 명령을 집을 수 있습니다.
그래서 앱도 최근 처리한 명령 id 집합(`RecentCommandIds`)으로 한 번 더 걸러 이중 실행을 막습니다.
엄격한 1회 실행이 꼭 필요해지면 Durable Object로 옮기면 되고, 위 API 계약은 그대로 쓸 수 있습니다.

(이전 구현은 `cmd:` 개별 키 + `claim:` 키 + `list`였습니다. `list`가 무료 한도에 걸려
단일 키 큐로 바꿨고, `claim:` 키도 함께 없앴습니다.)

## 명령 백엔드 (v0.9.0 PR 3 → **DO 1단계: relay 1대 선전환**, 2026-12-25)

- `worker/src/backend/`에 `CommandBackend` 인터페이스(`types.ts`)와 어댑터가 있습니다. `KVCommandBackend`(`kv-backend.ts`)는 기존 `worker/src/store.ts`를 그대로 위임하는 호환 어댑터이고, `DOCommandBackend`(`do-backend.ts`)는 SQLite Durable Object `CommandQueueDO`(`command-queue-do.ts`)를 내부 JSON op로 부릅니다. `index.ts`는 `createCommandBackend(env)`로 고른 백엔드로 `/cmd`·`/next`·`/result`·`/result/:id`·`/status`를 배선합니다. 결과(`RESULTS` KV)·업로드 임시 파일(`/upload`·`/file/:id`)은 양쪽 모두 KV 그대로입니다.
- **기본값은 KV**입니다. `COMMAND_BACKEND`(없음/모름 = `kv`, `kv`, `do`, `auto`)에 더해, DO로 가려면 **① 바인딩 `COMMAND_DO`**와 **② `DO_RELAY_ALLOWLIST` 게이트**(비어 있으면 게이트 없음, 값이 있으면 이 배포의 `RELAY_ID`(기본 `default`)가 목록에 있어야 함)를 모두 통과해야 합니다. 하나라도 아니면 조용히 KV로 남습니다(`GET /health`의 `backend`·`backendReason`: `kv_default`·`kv_flag`·`do_binding_missing`·`do_relay_not_allowlisted`·`do_enabled`).
- **relay 1대만 켜는 방법** — `wrangler.toml`의 `DO 1단계` 주석 블록 참고: relay 배포 `[vars]`에 `COMMAND_BACKEND="auto"`, `RELAY_ID="relay"`, `DO_RELAY_ALLOWLIST="relay"`를 넣고 `[[durable_objects.bindings]] name="COMMAND_DO" class_name="CommandQueueDO"` + `[[migrations]] tag="v1" new_sqlite_classes=["CommandQueueDO"]` 주석을 해제해 배포합니다. **실제 계정 기준선 기록 전에는 이 주석을 해제하지 않습니다.**
- **즉시 롤백** — `COMMAND_BACKEND="kv"`로 바꿔 배포(또는 변수 변경)하면 KV 경로가 즉시 살아납니다. KV 데이터·`store.ts`는 지우지 않으며, DO에 남은 진행 중 명령은 `GET /status`·DO 테이블에서 확인해 `POST /cmd`로 재투입할 수 있습니다(`AI/DESIGN-durable-objects.md` §8.3).
- **DO 1단계 동작** — 스키마 마이그레이션 v1·v2(`commands`·`device_state`) + v3 `command_meta`(v0.7.0 선택 필드 `issuedAt`·`expiresAt`·`attempt` 보존). `queued → claimed → success|failed`, `expires_at <= now → expired`, `lease_until <= now → queued`(최대 3회 배달, 이후 `failed`/`lease_expired`). lease는 앱 실행 가드와 같은 **일반 45초·`upload_file` 95초**(명령 TTL 상한). 같은 id·같은 `dedupe_key`는 `duplicate:true`로 새 행을 만들지 않습니다. `device_state.state='paused'`면 `/next`는 204, 새 `/cmd`는 409이며 `pauseQueue`/`resumeQueue` 메서드로 바꿉니다(라우트 연결은 후속 PR).
- **무료 한도 보호** — 빈 `/next` 폴링은 **SQLite 행 쓰기 0회**(대기 없음·lease 유효 모두 SELECT만; 테스트로 고정), `queueLength`도 읽기 전용. alarm을 쓰지 않아 유휴 시 DO 요청 0회이고, 요청당 SQL은 동기 몇 문장(수 ms)으로 끝납니다. **WebSocket Hibernation은 앱이 WebSocket 폴링으로 바꾸는 후속 PR의 전제**이며, 1단계는 기존 HTTP 폴링을 유지합니다(3초 고정 1대 = 28,800 DO 요청/일 < 무료 100,000/일, 단일 DO 객체 1개만 사용).
- 전체 설계·상태 전이표·무료 한도 분석·rollback 절차·구현 노트는 [`AI/DESIGN-durable-objects.md`](../AI/DESIGN-durable-objects.md)를 보세요.

## 저장소에 넣지 않는 것

`.dev.vars`, 실제 KV id가 채워진 개인 설정, 토큰 원문, `node_modules/`, `.wrangler/`는 커밋하지 않습니다.
`wrangler.toml`에는 id 자리표시자(`REPLACE_WITH_...`)만 둡니다.
