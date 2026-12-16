# AI/CHANGELOG — 빌드·검증 기록

형식: 날짜 · 버전 · 브랜치/커밋 · 통과 항목 · 남은 점검.

## 2026-12-16 · 0.2.0 (debug) · `feat/worker-relay-and-commands`

**범위**: MVP ② Cloudflare Worker 릴레이·명령 API + 앱 폴링 클라이언트·명령 5종 실행기,
그리고 PR #1 검수 참고사항 3건 반영.

### Worker (`worker/`)

- Wrangler 프로젝트: `wrangler.toml`(KV `CMDQ`·`RESULTS`), `package.json`, `tsconfig.json`(+`tsconfig.test.json`), `src/index.ts`
- 라우트: `POST /cmd`(명령 넣기, TTL 120초) · `GET /next`(대기 1건, 없으면 204) · `POST /result`(TTL 600초) · `GET /result/:id` · `GET /health`
- 인증: `Authorization: Bearer <RELAY_TOKEN>`, 양쪽을 SHA-256으로 접은 뒤 고정 길이 XOR 비교(타이밍 노출 없음). 토큰 미 설정 시 전면 401
- 검증: 허용 명령 5종만, 명령별 필수 인자(`open`은 `https://`만), id 형식, 본문 8MB 상한(413)
- 큐 순서: 키를 `cmd:<13자리 ms>:<id>`로 만들어 KV `list()` 사전순 = FIFO
- 재배달 방지: `claim:<id>` 키에 폴러 토큰을 쓰고 재확인한 뒤 `cmd:` 키 삭제. KV의 원자성 한계는 `worker/README.md`에 명시하고 앱 쪽 id 기억으로 이중 방어
- 문서: `worker/README.md`(배포·토큰 발급/재발급·smoke test·한계), `.dev.vars.example`. 실제 토큰·KV id는 커밋하지 않음(`wrangler.toml`은 자리표시자)

### 앱 (`app/`)

- `relay/` 신규: `Json`(org.json 없는 최소 파서/직렬화 — JVM 테스트 가능), `RelayCommand`·`CommandParser`(2차 검증), `RecentCommandIds`(1회 실행), `PollBackoff`(3→6→12…최대 60초), `PollPlanner`, `RelayClient`(Bearer, 오류 분류), `ResultPayload`(결과 직렬화·크기 상한), `StateProbe`, `ScreenshotPolicy`, `ServiceStartPlan`, `RelayPoller`, `WebCommandRunner`
- `RemoteService`: 폴링 시작/정지(정리 시 스레드 종료), 상태 줄(`relayNote`) 발행, `onTimeout(startId, fgsType)` 대응, 인텐트 null 재시작 시 마지막 주소 복구, `ACTION_STOP`은 WebView 생성 전 처리, 알림 발행은 메인 스레드로 통일
- `RemoteWebContainer`: `loadUrl()` 안에서 HTTPS 재검증(거부 시 WebView 미생성), `onPageFinished`/`onReceivedError` 대기열(`awaitPageFinished`), 화면 Window 참조(PixelCopy용)
- `web/ScreenCapture`: `PixelCopy`(창에 붙어 있을 때) → 실패/백그라운드 시 `Canvas` draw → 1080px 리샘플 → JPEG 60 → base64, 전부 빈 화면이면 실패 응답
- 명령 5종: `open`(페이지 완료 최대 15초), `click`(selector JS 클릭/좌표 `MotionEvent`), `eval`(10초 제한), `state`(URL·title·video), `screenshot`(설정 토글·비밀번호 포커스 시 거부)
- `MainActivity`: 릴레이 시트에 "screenshot 거부" 토글 추가, 시트를 `onDestroy`에서 닫아 창 누수 방지, 상태 갱신을 메인 스레드로
- 토큰은 여전히 `EncryptedSharedPreferences`에만 있고 화면·알림·로그·결과 본문에 넣지 않음(테스트로 확인)

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` | 통과 — **103개**, 실패 0 (기존 52 + 신규 51: JSON·명령 파싱·중복 id·백오프·결과 직렬화·캡처 차단·상태 파싱·서비스 재시작 계획) |
| `./gradlew assembleDebug` | 성공 — `app/build/outputs/apk/debug/app-debug.apk` (약 4.4MB) |
| Worker `npm test` (Node 22.24) | 통과 — **21개** (401 3종·토큰 미설정 차단·명령 검증·TTL 120초·FIFO·재배달 방지·결과 저장/조회/404·메서드/경로·413) |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit` (src·test) |
| 위험 권한 | 0건 — ② 단계에서 권한 추가 없음(기존 6개 유지) |
| 토큰 하드코딩·노출 | 0건 (Worker secret, `EncryptedSharedPreferences`, 로그·알림·결과 미포함) |

### 남은 점검 (병합 전)

- 실제 Worker 배포 + 공기계 왕복(`open`→`state`→`screenshot`, 잘못된 토큰 401) — Worker KV id·토큰은 배포하는 쪽이 넣음
- 실기기 RAM 누수(10회 open/close, `dumpsys meminfo`) — ① 단계부터 남아 있는 항목
- Android 15 `dataSync` 6시간 제한: `onTimeout`에서 안전하게 멈추도록 했고, VOD 장시간 시청에는 `mediaPlayback` 타입 전환(권한 `FOREGROUND_SERVICE_MEDIA_PLAYBACK`)이 더 맞을 수 있음 — 별도 논의
