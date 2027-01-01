# S26 Ultra KWGT 위젯 — `GET /metrics` JSON 띄우기

S21(Termux) `s21-worker`의 `status_metrics` 모듈이 15분(900초)마다 Cloudflare Worker
`POST /metrics`로 최신 지표 1건을 덮어쓰고, 갤럭시 홈 화면 **KWGT**는 `GET /metrics`로 그것을 읽는다.
응답 JSON 한 건에 배터리·RSS·디스크·큐 건수·플래그·AI 상태와 **시간대별(아침·낮·저녁·밤) 뉴스·일정 문구**가
함께 들어 있어, 위젯 수식이 현재 `slot`에 맞는 줄을 자동으로 고른다.

> 이 문서의 토큰·계정 값은 모두 **자리표시자**다. 실제 토큰을 문서·PR·스크린샷·공유 프리셋에 넣지 않는다.

## 1. 먼저 Worker 에 읽기 토큰을 따로 둔다 (권장)

`GET /metrics`는 아래 둘 중 하나로만 열린다(무인증 공개 없음).

| Worker 환경변수 | `GET /metrics` 인증 | 비고 |
| --- | --- | --- |
| `METRICS_READ_TOKEN` 설정 | **그 토큰만** 허용 | 읽기 전용 — 새어도 `/cmd` 등 제어는 못 함 |
| 미설정 | `RELAY_TOKEN` 요구 | 제어 토큰과 같은 토큰이라 위젯에는 비권장 |

```bash
# Worker 폴더에서 (실제 값은 대화·파일·git에 남기지 않는다)
npx wrangler secret put METRICS_READ_TOKEN
npx wrangler deploy          # 이 작업 범위에서는 배포하지 않음 — 운영자가 직접
```

- `POST /metrics`는 `METRICS_READ_TOKEN`으로는 못 하고 `RELAY_TOKEN`만 받는다(S21이 push).
- URL은 `https://kkabi-remote-web-relay.<계정>.workers.dev/metrics` (예시 자리표시자).
- 아직 S21이 한 번도 push하지 않았으면 `404 { "ok": false, "error": "not_found" }`,
  토큰이 틀리면 `401`이다. 응답 헤더는 `Content-Type: application/json`, `Cache-Control: no-store`.

## 2. KWGT 에서 인증 헤더를 보내는 방법

KWGT 수식 `$wg(...)$`는 **URL만 받고 헤더를 붙일 수 없다**(Kustom HQ `wg` 레퍼런스).
그래서 `Authorization: Bearer ...`가 필요한 이 엔드포인트는 아래처럼 **한 번 받아 파일(Global)에 저장**한 뒤
`$wg`로 그 파일을 파싱하는 2단 구조로 쓴다.

### 권장: Kustom Flows(WebGet) → Text Global 저장 → `$wg`

1. KWGT 편집기 → **Globals** → Text Global 추가, 이름 `metrics_json` (값은 비워 둠 — Flow가 파일 경로로 채움).
2. **Flows** → 새 Flow:
   - 트리거: `cron` — `*/15 * * * *` (S21 push 주기와 맞춤. 15분보다 자주 받아도 KV 읽기만 늘고 무해)
   - 액션 1: **WebGet**
     - URI: `https://kkabi-remote-web-relay.<계정>.workers.dev/metrics`
     - Headers(옵션): `Authorization: Bearer <METRICS_READ_TOKEN>`
   - 액션 2: **Store to Global** — 대상 `metrics_json` (WebGet 결과 JSON 파일 경로가 들어감)
3. 위젯 텍스트에 수식 `$wg(gv(metrics_json), json, .device.battery_pct)$` 처럼 쓴다.

> Kustom Flows 의 WebGet `headers` 옵션은 커뮤니티 안내 기준으로 동작하며, 이 저장소에서 실기기 KWGT로
> 끝까지 검증하지는 않았다. 기기에서 먼저 `metrics_json` Global 이 파일 경로인지 확인한 뒤 수식을 붙인다.
> Tasker 를 쓴다면 **HTTP Request**(Authorization 헤더 지정) → 결과를 변수/파일로 저장해도 같은 방식으로 쓸 수 있다.

**주의**
- 토큰은 **헤더에만** 넣는다. URL 쿼리에 토큰을 붙이는 방식은 Worker가 받지 않는다(쿼리 토큰 파라미터 없음).
- 프리셋 내보내기·공유를 하면 그 안에 헤더의 토큰이 함께 나간다. 공유용 프리셋은 토큰만 빼고 내보낸다.
- 프리셋 백업 파일도 토큰이 든 파일로 보고 공개 장소에 올리지 않는다.

## 3. 응답 JSON 필드

| 필드 | 예 | 뜻 |
| --- | --- | --- |
| `updated_at` | `"2027-01-01T00:50:01+09:00"` | S21 이 지표를 만든 시각(ISO 8601 KST) |
| `slot` | `morning` · `day` · `evening` · `night` | KST 기준 자동 판정: `06~11` 아침 · `11~19` 낮 · `19~24` 저녁 · `00~06` 밤 |
| `device.battery_pct` | `82` / `null` | 배터리 % (`termux-battery-status` 미지원이면 null) |
| `device.charging` | `true` / `false` / `null` | 충전 중 여부(CHARGING·FULL → true) |
| `device.temp_c` | `31.5` / `null` | 배터리 온도(℃) |
| `worker.rss_mb` | `45.2` / `null` | 워커 프로세스 RSS(MB) |
| `worker.disk_free_mb` | `12345.6` / `null` | 남은 디스크(MB) |
| `worker.log_bytes` | `4096` | `worker.log` 크기(바이트) |
| `worker.interval_seconds` | `900` | push 간격(초) |
| `queue.open` `running` `done` `failed` | `1` `0` `12` `2` | s21-task-queue 카운트 |
| `flags.<이름>` | `true` / `20` | 모듈 on/off·한도 요약(bool/int만) |
| `ai.provider` `configured` `groq` `openrouter` | `"gemini"` `true` … | AI provider 상태(키 원문 없음) |
| `ticker.<slot>.title/news/schedule/note` | `"아침"`, `"…"` | 시간대별 위젯 문구(기본 최대 360자 · 뉴스는 헤드라인 5개를 `" · "` 로 이은 한 줄, 일정은 `/dinner/` 오늘·내일 휴무를 `" | "` 로 이은 한 줄 · `\n` 없음, 비밀값 마스킹됨) |
| `news_status` (선택) | `{"date":"2027-01-01","issue":366,"state":"published","pr":null}` | 오늘 주니어 신문 발행 상태. `state`=`published`(✓ 제N호) · `pr_open`(PR 대기) · `draft` · `pending`(미발행) · `unknown`. 토큰·근거 없으면 필드 없음/`null` |
| `gh_status` (선택) | `{"open_prs":1,"ci_ok":3,"ci_fail":0,"ci_pending":1}` | 열린 PR 수·최근 Actions run workflow별 최신 결과 집계. 토큰 없음·조회 실패 시 필드 없음/`null` |

## 4. 수식 예시 (`$wg(...)$`)

`metrics_json` 은 Flow가 채우는 Text Global 이름이다. 모두 `json` 파서(JSONPath)를 쓴다.

```text
배터리 %      $wg(gv(metrics_json), json, .device.battery_pct)$%
충전 표시     $if(wg(gv(metrics_json), json, .device.charging)=true, "⚡", "")$
배터리 온도   $wg(gv(metrics_json), json, .device.temp_c)$℃
워커 RSS      $wg(gv(metrics_json), json, .worker.rss_mb)$ MB
디스크 여유   $wg(gv(metrics_json), json, .worker.disk_free_mb)$ MB
로그 크기     $wg(gv(metrics_json), json, .worker.log_bytes)$ B
큐 대기       대기 $wg(gv(metrics_json), json, .queue.open)$ · 진행 $wg(gv(metrics_json), json, .queue.running)$ · 완료 $wg(gv(metrics_json), json, .queue.done)$ · 실패 $wg(gv(metrics_json), json, .queue.failed)$
AI 상태       $wg(gv(metrics_json), json, .ai.provider)$ $if(wg(gv(metrics_json), json, .ai.configured)=true, "ON", "OFF")$
갱신 시각     $wg(gv(metrics_json), json, .updated_at)$
```

### 시간대에 따라 뉴스·일정 줄 자동 전환

**방법 A — 응답의 `slot` 값 그대로 (권장, 휴대폰 시간대와 무관하게 S21 KST 기준)**

```text
제목    $wg(gv(metrics_json), json, ".ticker." + wg(gv(metrics_json), json, .slot) + ".title")$
뉴스    $wg(gv(metrics_json), json, ".ticker." + wg(gv(metrics_json), json, .slot) + ".news")$
일정    $wg(gv(metrics_json), json, ".ticker." + wg(gv(metrics_json), json, .slot) + ".schedule")$
메모    $wg(gv(metrics_json), json, ".ticker." + wg(gv(metrics_json), json, .slot) + ".note")$
```

**방법 B — 휴대폰 시계(`$df(H)$`)로 직접 고르기 (slot 과 같은 경계 06/11/19)**

```text
$if(df(H)>=6 & df(H)<11, wg(gv(metrics_json), json, .ticker.morning.news), df(H)>=11 & df(H)<19, wg(gv(metrics_json), json, .ticker.day.news), df(H)>=19, wg(gv(metrics_json), json, .ticker.evening.news), wg(gv(metrics_json), json, .ticker.night.news))$
```

일정·메모도 같은 식에서 `.news`만 `.schedule` / `.note`로 바꾸면 된다.

### 비어 있는 시간대 문구 처리

어떤 슬롯의 `news`·`schedule`·`note`는 빈 문자열 `""`일 수 있다. 빈 줄이 남기 싫으면 감싼다.

```text
$if(wg(gv(metrics_json), json, ".ticker." + wg(gv(metrics_json), json, .slot) + ".note")="", "", wg(gv(metrics_json), json, ".ticker." + wg(gv(metrics_json), json, .slot) + ".note"))$
```

## 5. 동작 확인 순서

1. Worker 재배포 후 `METRICS_READ_TOKEN` 설정(운영자 수동 단계).
2. S21 `config.json`의 `modules.status_metrics`를 켠다 — `enabled: true`, `relay_url`에 Worker 주소,
   `.env`에 `RELAY_TOKEN`(push용). 다음 실행(또는 재시작)에서 바로 1회 push.
3. 로컬 PC에서 응답 확인:

```bash
curl -s -H "Authorization: Bearer <METRICS_READ_TOKEN>" \
  "https://kkabi-remote-web-relay.<계정>.workers.dev/metrics" | head -c 400
```

4. KWGT Flow를 한 번 수동 실행 → `metrics_json` Global이 파일 경로가 됐는지 → 위 수식 하나씩 확인.
