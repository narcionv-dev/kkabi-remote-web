# AI/CHANGELOG — 빌드·검증 기록

형식: 날짜 · 버전 · 브랜치/커밋 · 통과 항목 · 남은 점검.

## 2026-12-17 · 0.3.0 (versionCode 3) · `feat/keep-screen-on-v030`

**범위**: 사용자 요청 "안 꺼지게 업데이트"(2026-12-16 16:48) — 화면 꺼짐 방지·최저 밝기·폴링 상태 상세. PR #5, `main` `84a92a3`에서 분기.

### A. 화면 꺼짐 방지 (`FLAG_KEEP_SCREEN_ON`)

- `state/ScreenAwake.kt`(순수 Kotlin): `ScreenAwakeSettings`(keepScreenOn·dimScreen, 기본 둘 다 ON)과 `ScreenAwakePolicy.plan(settings, active, running)` — **화면이 앞에 있고(`onStart`~`onStop`) 서비스가 실행 중(시작 중 포함)** 일 때만 화면을 잡는다. 중지·앱 이탈 시 `false`
- `MainActivity`: `onStart`·`render(상태 갱신)`에서 `applyScreenAwake()` → `window.addFlags(FLAG_KEEP_SCREEN_ON)`; 중지(`ACTION_STOP`·서비스 정리로 `phase == IDLE`)나 `onStop`에서는 `clearFlags`로 해제

### B. 최저 밝기(번인·발열·배터리 절감)

- 같은 정책이 `brightness = 0.01f`(=`DIM_BRIGHTNESS`)를 지시하면 `window.attributes.screenBrightness`에 적용
- 토글을 끄거나 서비스·액티비티를 벗어나면 `brightnessOverride()`가 `WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE`(**-1f**)을 돌려주어 **기기 기본 밝기로 원복**(밝기 오버라이드 잔류 없음)
- `web/ScreenAwakeStore.kt`: 두 토글을 `SharedPreferences`(`screen_awake_settings`)에 저장 — 화면 회전·Activity 재생성·앱 재시작 뒤에도 유지(저장값 없으면 기본 ON)
- 누수 방지: Activity/Window 참조를 Service·싱글톤·저장소에 두지 않고, `screenActive` boolean과 설정 값만으로 판단. 토글 상태는 Activity 필드(값 객체)로 캐시해 1초 주기 상태 갱신에서 SharedPreferences를 다시 읽지 않음

### C. 폴링 상태 상세

- `state/PollReport.kt`: `PollPhase`(NOT_CONFIGURED·IDLE·EXECUTING·ERROR·STOPPED)·`PollReport`(최근 확인 시각, 연속 실패, HTTP 코드, 다음 재시도 간격, 실행 명령, 사유)·`PollReportText`(화면용 `line`, 알림용 `compact`)
- `RelayPoller`: `RelayStatus`가 `atMillis`·`httpStatus`·`failures`·`nextDelayMillis`를 들고 `report`로 내보낸다. 오류는 백오프를 먼저 계산해 "몇 초 뒤 재시도"를 함께 남김(응답 없음이면 HTTP 코드 생략)
- `RemoteService.publishRelayStatus()`: `relayNote`(한 줄 요약)와 `poll`(상세)을 함께 상태에 올리고, `cleanup()`에서 `poll = null`로 정리. 알림 본문은 `재생 상태 · URL` + 폴링 한 줄(토큰·Authorization은 어느 쪽에도 넣지 않음)
- `MainActivity`: 상태 카드에 `폴링:` 줄 추가(릴레이 미설정/아직 기록 없음/정상 대기/실행 중/오류)

### D. 버전·문서

- `app/build.gradle.kts`: `versionCode = 3`, `versionName = "0.3.0"`
- `README.md`(화면 꺼짐 방지·상태 표시), `AI/TASKS.md`(④ 마일스톤·진행 기록), 이 파일 갱신

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` | 통과 — **139개**, 실패 0 (기존 111 + 신규 28: `ScreenAwakePolicyTest` 10·`PollReportTextTest` 12·`RelayStatusReportTest` 6) |
| `./gradlew assembleDebug` | 성공 — `app/build/outputs/apk/debug/app-debug.apk`, `versionName 0.3.0` / `versionCode 3` |
| APK 권한(`aapt2 dump permissions`) | 7개 — `INTERNET`, `ACCESS_NETWORK_STATE`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, `FOREGROUND_SERVICE_MEDIA_PLAYBACK`, `POST_NOTIFICATIONS`, `WAKE_LOCK`. 0.2.0과 동일, 위험 권한 추가 0건 |
| 토큰 노출 | 폴링 상세·알림 본문 모두 시각·횟수·HTTP 코드·간격만. 테스트로 `Bearer`/`Authorization` 미포함 확인 |

### 남은 점검 (병합 전)

- 실기기: VOD 재생 중 자동 슬립 없이 유지되는지, 두 토글을 끄면 플래그·밝기가 즉시 원복되는지, 화면 회전·앱 재시작 뒤 토글 상태가 유지되는지
- 실기기 RAM 누수(10회 open/close, `dumpsys meminfo`) — ① 단계부터 남아 있는 항목

## 2026-12-16 · Worker 큐 단일 키 전환 (KV `list` 무료 한도 장애 복구) · `fix/kv-single-key-queue`

**증상**: 두 Worker(`kkabi-remote-web-relay`, `kkabi-remote-web-relay-kkaba`)의 `GET /next`가 `500`(Cloudflare error 1101).

**원인**: `store.ts`의 `takeNextCommand`가 폴링마다 `env.CMDQ.list()`를 호출 — 무료 플랜 `list` 1,000회/일 한도 초과(3초 폴링 = 28,800회/일).

**수정** (`worker/src/store.ts`, `worker/test/worker.test.ts`, `worker/README.md`):

- 큐를 **키 하나 `queue`에 `RelayCommand[]` JSON 배열**로 저장. `get`/`put`/`delete`만 사용, `list` 완전 제거, `claim:` 키도 제거
- `enqueueCommand`: `queue`를 읽어 만료 항목 정리 → 새 명령 추가(`at` 오름차순, 같은 `at`은 `id` 순) → `put`(TTL 120초)
- `takeNextCommand`: `queue`를 읽어 **비었으면 즉시 `null`(쓰기·삭제 0회)**. 만료·깨진 항목은 걸러내고 가장 오래된 1건을 꺼낸 뒤 남은 배열을 `put`(비었으면 `delete`). 깨진 JSON/배열이 아니면 키를 지우고 `204`(500으로 터지지 않음)
- `expirationTtl`은 KV 최소값(60초)을 지키도록 `Math.max(60, ttl)`
- 테스트: 메모리 KV에서 `list`를 아예 없애(호출 시 실패) `list` 0회를 강제. 빈 큐 폴링 get 1회·put 0·delete 0, FIFO, 같은 `at` 정렬, 만료·깨진 항목 정리, 200건 연속 수신, 왕복 — **28건 통과**, `tsc --noEmit`(src·test) 통과

**남은 점검**: 없음(두 Worker 재배포·실서버 왕복 검증 완료).

## 2026-12-16 · 0.2.0 (versionCode 2) · `feat/ci-and-mediaplayback-fgs`

**범위**: MVP ③ 릴리즈·고정 서명 CI + 동적 `mediaPlayback` Foreground Service 전환 + ② 단계 검수 후 요청 3건.

### A. 동적 `mediaPlayback` FGS 전환 (Android 15 대응)

- `AndroidManifest.xml`: `FOREGROUND_SERVICE_MEDIA_PLAYBACK` 권한 추가, `RemoteService` `foregroundServiceType="dataSync|mediaPlayback"`(빌드된 APK에서 `0x3` 확인)
- `state/FgsTypePlan.kt`(순수 Kotlin): `desiredMode(playback)` — `paused == false`면 `MEDIA_PLAYBACK`, 일시정지·종료·`<video>` 없음이면 `DATA_SYNC`. `nextMode(current, playback)` — 같은 타입이면 `null`(1초 주기 상태 읽기에서 `startForeground` 중복 호출 방지). `typeOf()`는 `ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC`(1)/`..._MEDIA_PLAYBACK`(2)와 같은 값(`javap -constants`로 확인)
- `RemoteService`: 시작 시 항상 `dataSync`로 `ServiceCompat.startForeground`, 1초 재생 상태 확인에서 타입이 바뀔 때만 재선언. 전환이 실패해도(권한·시스템 정책) 이전 타입으로 계속 돌고 상태 줄에 까닭 기록. `cleanup()`에서 타입 기억을 지워 다음 시작이 `dataSync`로 다시 선언되게 함. `onTimeout(startId, fgsType)` 폴백(`stopSelf`)은 그대로 유지
- 단위 테스트 8건(`FgsTypePlanTest`): 재생 중/일시정지/null, 버퍼링(`readyState` 0·2), 중복 호출 없음, 재생 종료 후 복귀, 타입 값, 재생↔정지 반복에서 전환 1회씩

### B. ② 단계 검수 후 요청 3건

1. `app/build.gradle.kts`: `versionCode = 2`, `versionName = "0.2.0"` 동기화. `KEYSTORE_PATH`(또는 `KEYSTORE_FILE`)·`KEYSTORE_PASSWORD`·`KEY_ALIAS`·`KEY_PASSWORD`가 모두 있고 키스토어 파일이 실제로 있을 때만 `signingConfigs.release`를 만들고, 없으면 `debug` 서명으로 폴백(빌드가 깨지지 않음). 키스토어·비밀번호는 커밋하지 않음(`.gitignore`에 `*.jks`·`*.keystore`·`/keystore/`·`*.apk.sha256`)
2. `RemoteService`: `WifiLock.acquire()`를 `runCatching { ... }.getOrNull()`로 방어 — 락을 못 잡아도 재생은 계속
3. `.github/workflows/ci.yml` 신규:
   - 트리거: `push`(`main`) · `pull_request`(`main`), 같은 ref의 이전 실행은 취소(`concurrency`)
   - `android` 작업: `actions/setup-java` JDK 17(temurin) + `android-actions/setup-android` → `./gradlew testDebugUnitTest` → `./gradlew assembleDebug` → (시크릿 있으면) 키스토어 base64 복원 후 `assembleRelease` → APK를 `kkabi-remote-web-v{versionName}-debug.apk` / `-release.apk`로 이름 정리(+release SHA-256) → `apksigner`로 서명자 DN·SHA-256 기록 → `aapt2 dump permissions`로 권한·`foregroundServiceType` 기록 및 위험 권한(`accessibility`·`SYSTEM_ALERT_WINDOW`·`READ_SMS`) 포함 시 실패 → 아티팩트 업로드(debug 필수, release는 있을 때만)
   - `worker` 작업: Node 22 + `npm ci`(`worker/package-lock.json` 캐시) → `npm run typecheck` → `npm test`

### C. 문서

- `AI/TASKS.md` ③ 체크박스·진행 기록·DoD 갱신, `AI/CHANGELOG.md`(이 항목)·`README.md`(FGS 타입 설명·CI 줄) 갱신

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` | 통과 — **111개**, 실패 0 (기존 103 + 신규 8) |
| `./gradlew assembleDebug` | 성공 — `app/build/outputs/apk/debug/app-debug.apk`, `versionName 0.2.0` / `versionCode 2` |
| `./gradlew assembleRelease` (시크릿 env + 테스트 키스토어) | 성공 — `apksigner verify --print-certs` = `CN=kkabi test, O=kkabi, C=KR`(고정 키로 서명됨을 확인). 같은 명령을 env 없이 돌리면 `CN=Android Debug`(폴백 확인) |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit`(src·test) |
| Worker `npm test` | 통과 — **21개** |
| `npm ci --dry-run` | 통과 — `package-lock.json` 동기화 정상(CI의 `npm ci` 가능) |
| APK 권한(빌드 산출물 `aapt2 dump permissions`) | 7개 — `INTERNET`, `ACCESS_NETWORK_STATE`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, `FOREGROUND_SERVICE_MEDIA_PLAYBACK`, `POST_NOTIFICATIONS`, `WAKE_LOCK`. 위험 권한 0건 |
| `foregroundServiceType` | `0x3` = `dataSync|mediaPlayback` |

### 남은 점검 (병합 전)

- GitHub Actions에서 이 워크플로 첫 실행 로그 확인(PR #3 체크에서 확인)
- 실기기 확인: VOD 재생 중 알림·`dumpsys activity service`에서 FGS 타입이 `mediaPlayback`으로 바뀌는지, 일시정지하면 `dataSync`로 돌아오는지
- 실기기 RAM 누수(10회 open/close, `dumpsys meminfo`) — ① 단계부터 남아 있는 항목
- 실제 배포용 고정 키스토어를 GitHub Secrets(`KEYSTORE_BASE64` 등)에 넣어야 release APK가 그 키로 서명됨(지금은 시크릿이 없으면 debug 서명)

## 2026-12-16 · 0.1.0 (debug, ② 단계) · `feat/worker-relay-and-commands`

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
