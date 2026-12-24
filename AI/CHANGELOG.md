# AI/CHANGELOG — 빌드·검증 기록

형식: 날짜 · 버전 · 브랜치/커밋 · 통과 항목 · 남은 점검.

## 2026-12-25 · v0.8.5 슬립·자동 깨움 — 화면 꺼짐 안전 깨우기 · OLED `BLACK_OVERLAY` 수면 복구 (`0.8.5` / `versionCode 15`) · `feat/v085-sleep-wake-overlay`

**범위**: `main` `e1b246f` 기준. ① 원격 `wake`·`sleep`·`oled:true` 가 화면 꺼짐 상태에서 하는 안전 깨우기 판단과 실행, ② OLED `BLACK_OVERLAY` 수면 복구(포그라운드 복귀 시 강제 재적용 · 화면 꺼짐에서 덮개 아래로 바로 깨우기), ③ `state` 선택 상태 보고(`screenInteractive`·`keyguardSecure`·`wakeResult`).
**유지 제약(검증됨)**: `AndroidManifest.xml` 권한 7종 **그대로**(`INTERNET`·`ACCESS_NETWORK_STATE`·`FOREGROUND_SERVICE`·`FOREGROUND_SERVICE_DATA_SYNC`·`FOREGROUND_SERVICE_MEDIA_PLAYBACK`·`POST_NOTIFICATIONS`·`WAKE_LOCK`) — **권한 추가 0종**(`SYSTEM_ALERT_WINDOW`·`AccessibilityService`·`DISABLE_KEYGUARD` 없음), `AndroidManifest.xml`·`worker/`·`contracts/`·`.github/workflows/`·`tools/` **0줄 변경**, APK 첨부 없음(PR 단계·로컬 검증만).

### ① 화면 꺼짐 안전 깨우기 — `state/ScreenWakePlan.kt` 신규 · `state/ScreenWakeWindow.kt` 신규 · `RemoteService` · `MainActivity`

- **`ScreenWakePlan.decide(screenInteractive, keyguardSecure)`**(순수 Kotlin, JVM 테스트) — 원격 깨우기 결과를 `already_interactive`(화면이 이미 켜짐 — OS 깨우기 없음) · `keyguard_secure`(화면 꺼짐 + PIN·패턴·비밀번호 잠금 — **절대 우회하지 않고** 요청 없음) · `wakeup_requested`(화면 꺼짐 + 잠금 없음 — 안전한 깨우기 요청) 세 가지로 판단한다. `WAKEUP_LOCK_TIMEOUT_MILLIS = 5_000L`, `WAKEUP_LOCK_TAG = "kkabiRemoteWeb:wakeup"`.
- **`RemoteService`** — `wake`·`sleep`·`oled:true`(idempotent 경로 포함)에서 판단을 내려 `lastWakeResult` 로 기억하고, `wakeup_requested` 일 때만 ① `ScreenWakeWindow.request()`로 Activity 창에 `setShowWhenLocked(true)` + `setTurnScreenOn(true)`(API 27+, API 26 은 `FLAG_SHOW_WHEN_LOCKED`/`FLAG_TURN_SCREEN_ON`)을 요청하고, ② 기존 `WAKE_LOCK` 권한으로 `SCREEN_BRIGHT_WAKE_LOCK or ACQUIRE_CAUSES_WAKEUP` **최대 5초** wakeup WakeLock을 잡는다(`acquire(5000)` 타임아웃 + 5초 뒤 콜백 해제, `cleanup`/`onDestroy`에서 즉시 해제). 저장값(BLACK_OVERLAY·keepScreenOn)을 **먼저** 반영한 뒤 깨우므로 화면이 켜지자마자 Activity 가 새 설정대로 복구된다.
- **`ScreenWakeWindow`** — 서비스는 Activity·Window 참조를 갖지 않는다는 규칙 그대로 `WeakReference<Host>` 만 둔다. `MainActivity` 는 `onCreate` 에서 등록→ `onDestroy` 에서 해제하고, 콜백은 메인 스레드로 옮겨 `applySafeWakeupWindow()` 를 실행한다. 화면이 켜지고 잠금이 풀리면 `clearWakeWindowFlagsIfUnlocked()` 로 창 플래그를 되돌린다.
- **상태 문구** — `wakeup_requested` 면 `원격 깨우기… · 화면 켜기 요청` / `keyguard_secure` 면 `… · 잠금화면(PIN/패턴) 해제 필요` 를 `lastCommand` 에 붙인다(민감값 없음).

### ② OLED `BLACK_OVERLAY` 수면 복구 — `ScreenAwake.kt` · `MainActivity`

- **`ScreenAwakePolicy.foregroundPlan(saved, serviceRunning)` · `overlayRecoveryNeeded(currentlyShown, saved, serviceRunning)`** — 포그라운드 복귀(`onStart`/`onResume`) 계획. 서비스 실행 중이고 저장값 `blackOverlay=true` 면 `keepScreenOn=true`·밝기 `OVERLAY_BRIGHTNESS(0.004f)`·검정 덮개를 되살린다. 서비스가 멈췄으면(v0.7.1 불변) 저장값과 무관하게 덮개를 내린다.
- **`MainActivity.recoverScreenAwakeOnForeground()`** — `onStart`/`onResume` 마다 `ScreenAwakeStore.load()` 로 저장값을 **다시 읽어** 캐시·체크박스를 맞추고(멈춰 있는 동안 원격 `sleep`·`oled:true`·자동 깨움으로 바뀐 값을 반영), `applyScreenAwake(snapshot, force = true)` 로 `FLAG_KEEP_SCREEN_ON`·`screenBrightness`·`syncBlackOverlay(show, force)`(검정 뷰 VISIBLE·시스템 바 재숨김)를 **같은 값이어도** 다시 적용한다.
- 서비스 정지(`cleanup`)의 `RemotePowerPlan.onServiceStop` 저장값 정리와 스냅샷 `blackOverlay=false` 는 그대로 — stale black screen 없음.

### ③ 선택 상태 보고 — `RemotePowerPlan.statusData`

- `screenInteractive: Boolean?` · `keyguardSecure: Boolean?` · `wakeResult: String?` 를 **전달했을 때만** `state` 응답에 싣는다 — 기존 호출부·테스트의 키 집합은 그대로(값을 안 넘기면 키 없음). `RemoteService.currentStatus()` 는 `screenInteractive`·`keyguardSecure`(실시간)·`wakeResult`(마지막 판단, 없으면 생략)를 넘긴다.

### 테스트 — `ScreenWakePlanTest.kt` 신규 15건

- `already_interactive`(잠금 여부 무관) · `keyguard_secure`(**절대 깨우지 않음**) · `wakeup_requested`(`showWhenLocked`·`turnScreenOn`) · `wakeResult` 문자열 · wakeup WakeLock 5초 이하 · `WakeResult` wire 왕복 · 포그라운드 복귀 `blackOverlay` 복구(keepScreenOn·0.004f·덮개) · 복구 필요 여부 · 서비스 정지 stale overlay 제거(v0.7.1) · `statusData` 선택 키 미전달 시 없음/전달 시 포함 · `ScreenWakeWindow` WeakReference 등록·해제.

### 버전·문서

- `app/build.gradle.kts` `versionCode 14 → 15`, `versionName "0.8.4" → "0.8.5"`. `README.md`·`AI/TASKS.md`·`AI/CHANGELOG.md`·`AI/CHECKLIST-v081-device.md` 갱신.

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew --no-daemon testDebugUnitTest` (Gradle 8.9 / JDK 17, offline) | 통과 — **583/583**, 실패 0 (기준 568 + 신규 15) |
| `./gradlew --no-daemon lintDebug` | 통과 — **0 errors**, 5 warnings(오프라인 기준: DiscouragedApi·ChromeOsAbiSupport·SetJavaScriptEnabled·DataExtractionRules·ObsoleteSdkInt — 모두 기존) |
| `./gradlew --no-daemon assembleDebug` | 성공 — **35,388,201 bytes**, `versionCode 15` / `versionName 0.8.5`(로컬 검증용 — 전달 없음) |
| `aapt2 dump badging` | `versionCode='15' versionName='0.8.5'` · 앱 권한 **7종 유지**, 위험 권한 0 |
| 금지 범위 | `AndroidManifest.xml`·`worker/`·`contracts/`·`.github/workflows/`·`tools/` **0줄 변경** |

### 남은 미확인 (실기기 — 모두 `미확인`)

- **실기기 `SCREEN_OFF` 검증(물리 S21 필요)**: 화면 꺼짐 + 스와이프/잠금 없음에서 `sleep`·`wake`·`oled:true` 가 화면을 켜고 `BLACK_OVERLAY`/일반 화면으로 바로 들어오는지, `document.visibilityState=visible` 유지·폴링 계속.
- 화면 꺼짐 + PIN·패턴 잠금에서 `keyguard_secure` 로만 보고되고 잠금화면을 건드리지 않는지.
- 잠금이 풀린 뒤 `showWhenLocked`/`turnScreenOn` 플래그가 정리되는지(API 26 폴백 포함).
- Activity 가 이미 사라진 경우(최근 앱에서 닫힘) wakeup WakeLock 으로 화면만 켜지는 동작.
- 기존 실기기 14항목·v0.8.4 추가 항목의 `미확인` 전부.

## 2026-12-24 · v0.8.4 폴링 상한·`onTimeout` 정리·`CancelSlot` 경합 보강 (`0.8.4` / `versionCode 14`) · `fix/v084-fgs-timeout-poll-cap`

**범위**: `main` `3634588`(v0.8.3) 기준. 노션 「리모트웹」 `Vooy`(`일꾼`) 2026-12-24 18:10 KST 댓글 4가지와 PR #15 검수 비차단 메모(`CancelSlot` 경합) 반영 — ① DO+REST 1단계 0.75초 폴링 상한·백오프 가드, ② Android 15 `dataSync` 6시간 제한 `onTimeout` 정리·사용자 알림 보강, ③ `CancelSlot` 좁은 경합 최소 수정, ④ 실기기 체크리스트 `미확인` 항목 추가.
**유지 제약(검증됨)**: `AndroidManifest.xml`(권한 7종·`foregroundServiceType="dataSync|mediaPlayback"`)** 0줄 변경**, `worker/`·`contracts/` **0줄 변경**, `FgsTypePlan`의 "재생 중에만 `mediaPlayback`" 분류 그대로(폴링을 `mediaPlayback`으로 재분류해 제한을 우회하지 않음), APK 첨부 없음(PR 단계·로컬 검증만).

### ① 0.75초 폴링 상한·백오프 가드 — `state/PollCapGuard.kt` 신규 · `DynamicPollPolicy` · `RelayPoller`

- **`DynamicPollPolicy` 상수 추가** — `MAX_EMPTY_FAST_POLLS = 8`(빠른 폴링 중 연속 빈 응답 허용 횟수), `MAX_FAST_BURST_MILLIS = 60_000`(한 번 열린 빠른 폴링 구간 누적 상한), `FALLBACK_INTERVAL_MILLIS = 3_000`(상한 시 최소 간격), `FAST_RESET_QUIET_MILLIS = 60_000`(상한을 풀기 전 조용한 시간). 기존 0.75초/7초/30초/30초/500ms 규칙은 그대로.
- **`PollCapGuard`(순수 Kotlin)** — `nextInterval(now, base, standby, emptyPoll)`이 `DynamicPollPolicy`가 정한 간격을 받아: 빠른(0.75초) 간격 요청 구간에서 ② 연속 빈 응답이 8회면(=약 6초) 또는 ① 한 번 열린 빠른 구간이 누적 60초를 넘기면 `max(base, 3초)`로 내린다. 명령(`noteCommand`)을 받으면 빈 응답 횟수는 0으로 풀려 연달아 오는 명령은 그대로 0.75초로 받는다. 원래 간격이 유휴(7초 등)이고 마지막 명령 뒤 60초가 지나면 상한과 burst를 풀어 다음 명령부터 다시 0.75초 burst를 허용한다. `previewInterval`은 상태를 바꾸지 않고 화면·`state` 표시용 간격만 계산한다.
- **`RelayPoller`** — 빈 응답(Idle·Skip 비중복·Error)은 `intervalFor(config, emptyPoll = true)`, 명령 수신(Run·중복 결과 재전송)은 `pollCap.noteCommand(...)`로 알린다. 상한 진입·해제는 링버퍼 `POLL`에 한 번만 남긴다(`poll cap: …`/`poll cap cleared`). `currentIntervalMillis`(=`state.pollIntervalMillis`)도 `previewInterval`로 상한을 반영한다. `start()`/`stop()`에서 가드를 초기화한다.

### ② Android 15 `dataSync` 6시간 제한 `onTimeout` 정리·알림 — `RemoteService` · `strings.xml`

- **`onTimeout(startId, fgsType)` 순서 명시** — ① 토렌트 `pauseAllForTimeout()` → `stopAndCleanup(TIMEOUT_PAUSE_MESSAGE)`으로 진행 중 폴링·실행 중 명령(`RelayPoller.stop` → `CommandRunner.cancel` → `CancelSlot` 취소)·watchdog·WakeLock·WebView 정리 → ② `showTimeoutNotification()`으로 상주 알림(1001)과 분리된 사용자 알림(1002, 채널 `remote_web_timeout`, `IMPORTANCE_DEFAULT`) → ③ `stopSelf(startId)`.
- **상태·알림 문구** — `TIMEOUT_PAUSE_MESSAGE = "백그라운드 6시간 제한으로 일시 중지됨 — 앱을 열어 재개하세요"`. 알림 제목 "까비리모트 일시 중지됨", 본문 "백그라운드 6시간 제한으로 명령 확인이 멈췄습니다. 앱을 열면 한도가 초기화되고 다시 이어서 시작할 수 있습니다." — **URL·토큰 등 민감값 없음**, 알림 탭 시 `MainActivity` 열림(`setAutoCancel(true)`). Android 13+ `POST_NOTIFICATIONS` 미허용이면 알림만 건너뛴다.
- 동작 변경 없음 확인: `AndroidManifest.xml`의 `foregroundServiceType="dataSync|mediaPlayback"`와 권한 7종, `FgsTypePlan`(재생 중에만 `mediaPlayback`) 변경 0줄.

### ③ `CancelSlot` 좁은 경합 보강 — `relay/CancelSlot.kt` 신규(분리) · `WebCommandRunner`

- PR #15 검수 메모: `cancel()`이 맵에서 슬롯을 먼저 지워 `uploadFile()`의 `set{}` 등록보다 취소가 먼저 오면 취소 동작이 전달되지 않던 좁은 경합. 이제 `CancelSlotRegistry.cancel()`은 슬롯을 지우지 않고 `slot.cancel()`만 부른다 — 슬롯은 결과가 한 번 닫히거나(`OnceCallback` delegate의 `remove`) 조기에 빠질 때만 지운다.
- `CancelSlot`을 `synchronized`로 보강해 `set()`/`cancel()`이 어떤 순서·동시에 겹쳐도 취소 동작을 **정확히 한 번**만 실행한다(기존엔 양쪽이 동시에 실행할 수 있었음). `uploadFile` 취소 동작은 `once.fail("명령 실행이 취소되었습니다")`로 결과를 닫아 취소 슬롯을 정리한다(가드 타임아웃·서비스 중지 경로에서는 이미 settled/!running이라 무시).

### ④ 체크리스트 — `AI/CHECKLIST-v081-device.md`

- v0.8.4 추가 확인 항목 2개를 모두 **`미확인`**으로 추가: **A** `v0.8.3 upload_file` 실기기 성공 여부(12-24 실패했던 같은 페이지에서 실제 터치 트리거로 선택기·첨부·저장까지), **B** 앱이 항상 앞에 있는 상태 + OLED `BLACK_OVERLAY`로 `dataSync` 6시간 초과 폴링 유지.
- §2 FGS 생명주기 기록표에 `앱 전면 + OLED 블랙 오버레이 6시간 초과` 행(모든 칸 **`미확인`**), §3 업로드 표에 `v0.8.3 upload_file` 실기기 성공 행(**`미확인`**) 추가.

### 버전·문서

- `app/build.gradle.kts` `versionCode 13 → 14`, `versionName "0.8.3" → "0.8.4"`. `README.md`·`AI/TASKS.md`·`AI/CHANGELOG.md` 갱신.

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew --no-daemon testDebugUnitTest` (Gradle 8.9 / JDK 17, offline) | 통과 — **568/568**, 실패 0 (기준 551 + 신규 17: `PollCapGuardTest` 12 · `CancelSlotTest` 5) |
| `./gradlew --no-daemon lintDebug` | 통과 — **0 errors**, 8 warnings(기준과 동일: GradleDependency 3·DiscouragedApi·ChromeOsAbiSupport·SetJavaScriptEnabled·DataExtractionRules·ObsoleteSdkInt) |
| `./gradlew --no-daemon assembleDebug` | 성공 — 35,388,201 bytes, `versionCode 14` / `versionName 0.8.4`(로컬 검증용 — 전달 없음) |
| `aapt2 dump badging` | `versionCode='14' versionName='0.8.4'` · 앱 권한 **7종 유지**(INTERNET·ACCESS_NETWORK_STATE·FOREGROUND_SERVICE·FOREGROUND_SERVICE_DATA_SYNC·FOREGROUND_SERVICE_MEDIA_PLAYBACK·POST_NOTIFICATIONS·WAKE_LOCK), 위험 권한 0 |
| 금지 파일 | `worker/`·`contracts/`·`AndroidManifest.xml` **0줄 변경** |

### 남은 미확인 (실기기 — 모두 `미확인`)

- `v0.8.3 upload_file` 실제 터치 트리거 실기기 성공 여부(12-24 실패한 같은 페이지).
- 앱이 항상 앞에 있는 상태 + OLED `BLACK_OVERLAY`로 `dataSync` 6시간 초과 폴링 유지·`onTimeout` 정리·알림·`stopSelf` 실동작, 앱 전면 시 한도 초기화.
- 실기기 14항목·업로드 첨부 체크리스트 기존 `미확인` 항목 전부.

## 2026-12-24 · v0.8.3 `upload_file` 실제 터치 트리거 (`0.8.3` / `versionCode 13`) · `fix/v083-upload-chooser-tap`

**범위**: `main` `865031c`(v0.8.2) 기준 **`upload_file` 파일 선택기 타임아웃 결함** 수정 — v0.8.0~0.8.2가 JS `el.click()`으로 `input[type=file]`을 열던 트리거를 `tap_selector`와 같은 **실제 터치**(`dispatchPointTap`, `MotionEvent` DOWN/UP)로 바꾼다.
**실기기 증거(2026-12-24, 주민균 님 측 까비 공유)**: `POST /upload` → 기기 `GET /file/:id`(KV 단발 소비)는 정상. 파일 선택기 열기 단계에서 2회 모두 `시간 초과: 15000ms 안에 파일 선택기가 열리지 않았습니다` 실패 — Chromium WebView가 **user activation 없는 JS 클릭**으로는 파일 선택기를 열지 않는 제약으로 추정. 같은 페이지(`input[type=file][accept="image/*"]`)에 `DataTransfer`로 `File` 주입 + `change` 이벤트는 사진 2장 첨부·저장 정상 성공(우회 확인용 — 앱 기능으로 채택하지 않음).
**유지 제약(검증됨)**: `AndroidManifest.xml`(권한 7종)·`worker/`·`contracts/commands.json` **0줄 변경**, 결과 `data` 계약 `{ file_id, filename, mime, size, attached:true }` 동일, `UploadFilePolicy.kt`·`RelayPoller.kt`·`FgsTypePlan.kt` 0줄, APK 첨부 없음(PR 단계).

### ① 실제 터치 트리거 — `WebScripts.fileChooserTapScript` · `FileChooserTriggerPlan` · `WebCommandRunner`

- **`relay/WebScripts.kt` `fileChooserTapScript(selector?)` 신규** — `tapSelectorScript`와 같은 방식으로 대상을 뷰포트 가운데로 `scrollIntoView({block:'center',inline:'center',behavior:'instant'})`하고 CSS px 중앙 좌표·`viewport`·`visualViewport`·`dpr`·`scrollX/Y`를 돌려준다. `selector`가 없으면 문서의 첫 `input[type=file]`. 숨겨진 `input[type=file]`(display:none·0 크기)이면 연결된 `<label>`(`el.labels` 또는 `label[for=id]`)을 대신 누르고(`mode:'label'`), 직접 누르려는 자리를 label(또는 그 자식)이 덮고 있어도 label로 다시 시도한다. `disabled`·`not_found`·`in_iframe`·`not_visible`·`offscreen`·`obscured_by`(+`coveredBy`)를 표준 reason으로 돌려준다. **스크립트에 `el.click()` 없음** — JS 클릭은 user activation이 없어 선택기를 열지 못한다.
- **`relay/FileChooserTriggerPlan.kt` 신규(순수 Kotlin)** — ① `resolveTarget(parsed, info, originX, originY)`이 JS 결과를 `CoordinateMapper.cssToWebView` → `isInsideWebView` → `webViewToScreen`으로 CSS→WEBVIEW→SCREEN 좌표로 바꾸고 실패면 사유 문자열을 만든다(`obscured_by`는 `coveredBy` 포함). ② `Sequence`가 트리거 순서 **장전(ARMED) → 대상·좌표 확인(RESOLVED) → 실제 터치(DISPATCHED) → 전달(DELIVERED)** 를 강제한다(장전 전 좌표 확인·터치·전달, 좌표 확인 전 터치, 되돌리기·중복 거부. JS 클릭 폴백만 예외로 `ARMED → RESOLVED → DELIVERED`/`ARMED → DELIVERED` 허용).
- **`relay/WebCommandRunner.kt`** — `uploadFile`의 다운로드·임시 파일 저장·`arm`·`expire` 흐름은 그대로 두고, 장전 뒤 트리거를 `triggerFileChooserByTap`으로 교체: ① `ScreenCapture.ensureMeasured` + `updateViewportMetrics` + `evaluateJavascript(fileChooserTapScript)` ② `ViewportCache.updateFromPage` + `CoordinateMapper` 경로(`resolveTarget`) ③ `sequence.advanceTo(RESOLVED)`·`advanceTo(DISPATCHED)` 뒤 기존 **`dispatchPointTap(view, web.x, web.y)`**(`InputDevice.SOURCE_TOUCHSCREEN` `ACTION_DOWN` → 50ms → `ACTION_UP`, `recycle()`) ④ `onShowFileChooser`가 장전 파일을 전달하면 `Delivered`(DELIVERED 단계)·성공 결과, 실패·취소·타임아웃·`accepted=false`는 기존 `cancelActive`/`expire`로 임시 파일 즉시 삭제·늦은 선택기 `onReceiveValue(null)` 해제. ⑤ `not_visible`(보이는 입력도 label도 없음)일 때만 v0.8.0~0.8.2의 `fileChooserTriggerScript`(JS `el.click()`)를 `fallbackFileChooserClick`으로 마지막 시도한다(장전은 이미 끝난 상태).

### ② 문서·버전

- `AI/CHECKLIST-upload.md` — v0.8.3 기준(대상·관련 코드) 갱신, §3에 실제 터치 트리거·숨김 입력+label·실패 reason 확인 항목 추가, §4 "선택기가 안 열림" 메모 갱신, §5 기록표에 **2026-12-24 실기기 결과**(KV 소비 OK, JS `el.click()` 15초 타임아웃 2회, `DataTransfer` 우회 2장 성공)와 v0.8.3 실기기 재확인(미확인) 행 추가.
- `README.md` — `upload_file` 명령 표·기능 소개에 v0.8.3 실제 터치 트리거 반영.
- `app/build.gradle.kts` `versionCode 12 → 13`, `versionName "0.8.2" → "0.8.3"`.

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew --no-daemon testDebugUnitTest` (Gradle 8.9 / JDK 17, offline) | 통과 — **551/551**, 실패 0 (기준 538 + 신규 13: `FileChooserTriggerPlanTest` 10 · `WebScriptsTest` +1 · `FileUploadControllerTest` +2) |
| `./gradlew --no-daemon lintDebug` | 통과 — **0 errors**, 8 warnings(기준과 동일: GradleDependency 3·DiscouragedApi·ChromeOsAbiSupport·SetJavaScriptEnabled·DataExtractionRules·ObsoleteSdkInt) |
| `./gradlew --no-daemon assembleDebug` | 성공 — 35,386,265 bytes, `versionCode 13` / `versionName 0.8.3`(로컬 검증용 — 전달 없음) |
| `aapt2 dump badging` | `versionCode='13' versionName='0.8.3'` · 앱 권한 **7종 유지**(INTERNET·ACCESS_NETWORK_STATE·FOREGROUND_SERVICE·FOREGROUND_SERVICE_DATA_SYNC·FOREGROUND_SERVICE_MEDIA_PLAYBACK·POST_NOTIFICATIONS·WAKE_LOCK), 위험 권한 0 |
| 금지 파일 | `worker/`·`contracts/`·`AndroidManifest.xml`·`UploadFilePolicy.kt`·`RelayPoller.kt`·`FgsTypePlan.kt` **0줄 변경** |
| JS 스크립트 점검 | `fileChooserTapScript` 생성 결과(selector/없음 두 버전)를 Node 22 `--check`로 문법 확인 + mock DOM 10건(보이는 입력·첫 입력·숨김+label·`label[for]`·label 자식이 덮음·숨김+label 없음→`not_visible`·`obscured_by`·`disabled`·`offscreen`·`in_iframe`) 모두 통과 |

### 남은 미확인 (실기기 — 모두 `미확인`)

- v0.8.3 실제 터치 트리거로 파일 선택기 열림·`onShowFileChooser` 호출·`Uri.fromFile`(`allowFileAccess=false`) 전달·이미지 미리보기·저장 — 2026-12-24 실패했던 같은 페이지에서 재확인 필요.
- 숨겨진 `input[type=file]` + `<label>` 패턴, 보이지 않는 입력에서 `selector`로 업로드 버튼 지정.
- 95초 가드 안 성공·타임아웃/취소 시 임시 파일 삭제·늦은 선택기 `null` 해제의 실기기 재확인(단위 테스트는 `FileUploadController`·`FileChooserTriggerPlan`로 검증).

## 2026-12-24 · v0.8.2 UI/UX 다듬기 (`0.8.2` / `versionCode 12`) · `feat/v082-ui-ux-polish`

**범위**: `main` `39ec33a`(v0.8.1) 기준 **UI/UX 전용** 개선 — ① 첫 화면 WebView 넓히기(상세 패널 기본 접힘), ② 릴레이 설정 창(연결 테스트·토큰 보기/숨기기), ③ 상태 칩 색 구분·최근 명령 5줄 타임라인, ④ 원탭 전체화면, ⑤ 앱 화면 전용 일시정지/재개 · Wi‑Fi/모바일/오프라인 칩 · `needs_login` 배너 골격(노션 「리모트웹」 UI/UX 안전 항목 반영).
**유지 제약(검증됨)**: `worker/`·`contracts/`·`AndroidManifest.xml` **0줄 변경**(권한 7종·위험 권한 0), `RelayPoller.kt`·`FgsTypePlan.kt`·`UploadFilePolicy.kt` **0줄 변경**, `dataSync`/`mediaPlayback` FGS 분류 그대로, `RemoteWebContainer.attachTo()` 부착/분리 구조와 기존 모든 뷰 ID 보존. PR 단계이므로 APK 전달 없음. **`WebSocket Hibernation API` 전환은 다음 `v0.9.0` PR 4 범위다.**

### ① 첫 화면 WebView 넓히기 — `PanelPlan` · `activity_main.xml`

- `PanelPlan.detailsCollapsed()` 기본값을 **접힘(`true`)**으로 바꿨다. 기존 상세 8줄(`urlLine`·`titleLine`·`playbackLine`·`lastCommandLine`·`relayLine`·`pollLine`·`modeLine`·`torrentLine`)은 지우지 않고 `detailsPanel` 안에 그대로 두며 `자세히 ▾ / 접기 ▴` 토글로 보인다(선택은 `UiPanelStore`에 저장).
- 상태 카드: 배지 + 상태 칩(2줄) + 요약 2줄(`summaryPollLine`·`summaryCommandLine`) + 작은 동작 글자(`자세히`·`일시정지`·`전체화면`)로 여백·폰트 위계 정리.

### ② 릴레이 설정 창 — `dialog_relay_settings.xml` · `RelayClient` · `RelayConnectionCheck`

- **원탭 `연결 테스트`**: 저장 전 입력 URL·토큰(비웠으면 저장된 토큰)으로 `GET /status`를 단발 호출(`RelayClient.status()`, 연결 5초·읽기 8초, Bearer). 결과 한 줄 — 정상 연결(HTTP 200) / 인증 오류(401·403) / 주소·네트워크 오류 / 시간 초과 / 기타 오류. 테스트 중 버튼 비활성으로 중복 클릭 방지, 창을 닫으면 세대 번호로 늦은 결과 무시, 단일 스레드 실행기 정리. **토큰·URL 원문은 결과 문구·로그에 넣지 않는다**(순수 로직 `RelayConnectionCheck`로 테스트). `RelayClient`의 IOException 처리에 `SocketTimeoutException` → "시간 초과" 구분을 추가했다.
- **토큰 보기/숨기기**: `relayTokenInput` 옆 `보기/숨기기` 토글로 `textPassword ↔ textVisiblePassword` 전환(기본 숨김, 커서는 끝으로).

### ③ 상태 칩 · 최근 명령 5줄 — `StatusChipPlan` · `NetworkLink` · `RecentCommandTimeline`

- 상태 칩을 낱개 색상 알약으로 분리: `chipState`(릴레이 연결됨=초록/미설정=회색) · `chipScreen`(화면 유지=파랑/OFF=회색) · `chipMode`(활성=파랑/절전=호박) · `chipNetwork`(Wi‑Fi=초록/모바일=파랑/유선=파랑/오프라인=호박). `StatusText.stateChips()`는 같은 라벨을 ` · `로 이은 한 줄 그대로 유지(기존 테스트 그대로 통과).
- **네트워크 칩**은 기존 `ACCESS_NETWORK_STATE` 권한만으로 `ConnectivityManager.activeNetwork`의 Capability를 render 때마다 읽는다(새 권한 0, 백그라운드 리스너 없음). 모바일 자동 일시정지 옵션은 후속 PR 후보로 남긴다.
- `detailsPanel` 안에 **최근 명령 최대 5줄**(`recentCommandsText`, `HH:mm:ss · 명령명 · 결과/상태`) 미니 타임라인. 기존 `RingLog`의 `COMMAND_PICKUP`·`RESULT_SUCCESS`·`RESULT_FAILED`·`RESULT_QUEUED`만 해석하며 **명령 이름은 `CommandName.label` 허용 목록으로만** 바꾸고(모르는 이름은 `명령`), `detail` 문자열은 화면에 쓰지 않는다 → 토큰·인자 payload 미표시.

### ④ 원탭 전체화면 — `PanelPlan.chrome` · `controlsChip`

- 상태 카드의 `전체화면` 글자를 누르면 ① 상태 카드 · ② 주소 줄 · ③ 동작 줄 · ④ 설정 패널(+ 메모리 저장소 경고)을 모두 숨기고 `webArea` 위쪽 여백도 없앤다. 웹 영역 안 `webHost`의 **형제**인 반투명 `컨트롤 보기` 칩(우상단)으로 1탭 복귀(뒤로가기로도 복귀). 전체화면 값은 회전에는 `onSaveInstanceState`로 유지, 앱 재시작에는 일반 화면으로 돌아온다.

### ⑤ 앱 화면 전용 일시정지/재개 · `needs_login` 배너 골격 (노션 UI/UX 안전 항목)

- **일시정지/재개**: `RemoteService`의 로컬 인텐트 `ACTION_PAUSE`/`ACTION_RESUME`이 기존 `stopPolling()`/`startPolling()` 게이트만 재사용해 **명령 폴링만** 멈추고 다시 켠다. 서비스·WebView·재생·알림·전원 상태는 유지, `RelayPoller.kt` 0줄. `RemoteSnapshot.paused` → 배지 `일시정지`(호박), 폴링 요약 `폴링 · 일시정지됨(명령 수행 안 함)`, 버튼 문구 `일시정지 ↔ 재개`(실행 중에만 활성). 일시정지 중 다른 인텐트가 들어와도 폴링을 되살리지 않는다. 서비스 정리(`cleanup`)·중지 시 일시정지는 풀린다.
- **`needs_login` 안내 배너 골격**: 상태 카드 아래 `needsLoginBanner`(`visibility="gone"`) — `로그인 필요 — 큐 일시정지됨` + `로그인 열기`/`재개` 버튼 자리와 문자열만 추가. 백엔드(`needs_login` 감지·큐 일시정지)는 후속 PR 7에서 연결한다.

### 버전·문서

- `app/build.gradle.kts` `versionCode 11 → 12`, `versionName "0.8.1" → "0.8.2"`.

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` (Gradle 8.9 / JDK 17) | 통과 — **538/538**(0 실패: 신규 `StatusChipPlanTest` 4 · `NetworkLinkPlanTest` 4 · `RecentCommandTimelineTest` 9 · `RelayConnectionCheckTest` 9 · `PanelPlanTest` +2 · `StatusBadgePlanTest` +3 · `StatusTextUiTest` +1) |
| `./gradlew lintDebug` | 통과 — **0 errors**, 8 warnings(기준과 동일: GradleDependency 3·DiscouragedApi·ChromeOsAbiSupport·SetJavaScriptEnabled·DataExtractionRules·ObsoleteSdkInt) |
| `./gradlew assembleDebug` | 통과 — 35,402,315 bytes, `versionCode 12` / `versionName 0.8.2`(로컬 검증용 — 전달 없음) |
| 권한·매니페스트 | `aapt2 dump permissions`: 앱 권한 7종 유지(위험 권한 0), `AndroidManifest.xml` 변경 0줄 |
| 금지 파일 | `worker/`·`contracts/`·`AndroidManifest.xml`·`RelayPoller.kt`·`FgsTypePlan.kt`·`UploadFilePolicy.kt` **0줄 변경** |
| 기존 뷰 ID | `activity_main.xml`·`dialog_relay_settings.xml` 기존 ID 전부 보존(누락 0) |

### 남은 미확인 (실기기 — 모두 `미확인`)

- 실기기 레이아웃(좁은 화면 360dp에서 상태 칩 2줄·동작 글자 줄바꿈·겹침), 터치 타깃 크기(작은 글자 동작 `자세히`·`일시정지`·`전체화면`·`컨트롤 보기`), 다크모드/밝은 테마 표시.
- 실제 릴레이 서버에 대한 `연결 테스트` 동작(정상 200·401·네트워크 오류·시간 초과) — **`미확인`**(단위 테스트는 응답 분류만 검증).
- 전체화면 전환/복귀·회전 유지, 일시정지 중 폴링 정지와 `재개` 복귀, `needs_login` 배너는 골격만(후속 PR).

## 2026-12-23 · v0.8.1 비차단 가드 3건 (`0.8.1` / `versionCode 11`) · `fix/v081-upload-guards`

**범위**: 노션 「리모트웹」 `[까비]`(주민균 님 확정)·`[Muse]` 회신에 따른 2순위(v0.8.0 비차단 가드 3건) + 통합 개발 지시서 PR 1 기준. `main` `9cff71b`(v0.8.0) 기준, `v0.9.0` SQLite Durable Objects 전환과 독립.
**유지 제약(검증됨)**: 기존 API 계약·명령 형식 무변경(`contracts/commands.json` 0.8.0 그대로), `worker/src/store.ts` 0줄, KV 삭제 0건, `AndroidManifest.xml` 변경 0줄(권한 7종·위험 권한 0건), Android 15 `dataSync` 제한 우회용 `mediaPlayback` 재분류 없음. PR 단계이므로 APK 전달 없음.

### ① 45초 실행 가드 정합 — `RelayPoller`·`CommandGuardPolicy`·`CommandRunner.cancel`

- **`relay/CommandGuardPolicy.kt` 신규(순수 Kotlin)** — 일반 명령은 기존 45초(`RelayPoller.MAX_COMMAND_EXECUTION_MILLIS`) 그대로, `upload_file`·`set_file_input`은 다운로드 상한 **60초**(`WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS`) + 파일 선택기 대기 최대 **30초**(`UploadFilePolicy.MAX_TIMEOUT_MS`) + 준비·왕복 여유 **5초** = **95초**. Worker 기본 명령 TTL **120초** 안이며, 명령에 `expiresAt`이 있으면 남은 시간(`expiresAt - now`)을 넘지 않도록 줄이고(이미 지났으면 1ms), 항상 1ms 이상.
- **`relay/RelayPoller.kt`** — 명령 처리 흐름을 `명령 수신(onReceived) → 인자 검증(CommandParser.validate, upload_file은 UploadFilePolicy.validateCommandArgs까지) → 실행 가능 확인(중복 id 재실행 금지·expiresAt 만료 EXPIRED) → 타임아웃 설정(명령별 CommandGuardPolicy) → 실행(CommandRunner.run) → 성공/실패/타임아웃 → 상태 기록(CommandAckTracker + POST /result 1회)`으로 명확화했다. 인자 검증은 RUNNING·가드 설정 전에 하므로 잘못된 `upload_file` 인자는 실행 없이 FAILED로 닫힌다. 가드 타임아웃 때는 `runner.cancel(command.id)`로 실행기 작업도 취소한 뒤 TIMEOUT을 기록하고, `stop()`에서도 실행 중 명령을 취소하며 중지 뒤 늦은 콜백은 결과를 보내지 않는다(`!running` 가드).
- **`relay/WebCommandRunner.kt`** — `CommandRunner.cancel(commandId: String): Boolean` 기본 메서드 추가 + `CancelSlot`(스레드 안전). `uploadFile`은 취소 시 다운로드 스레드 인터럽트·60초 다운로드 타임아웃 취소·스테이징 파일 즉시 삭제·`FileUploadController.cancelActive`(장전 해제·임시 파일 삭제)를 수행한다. 늦게 도착한 `onShowFileChooser`는 `ReleaseNull`→`onReceiveValue(null)`로 해제되고, 취소 뒤 다운로드 결과·스테이징은 `cancelled` 확인으로 무시·삭제된다.

### ② `validateUploadCommandArgs` 입력 검증 강화 — `worker/src/upload.ts` (+ Android `UploadFilePolicy` 동일 규칙)

- args 키 화이트리스트(`file_id`·`filename`·`mime`·`selector`·`timeout_ms`·`timeoutMs`·`size`)와 파일 본문 `data` 명시 거부 — 파일 본문이 명령 큐에 들어가지 못하게 한다.
- `file_id` 32자리 소문자 16진수, `filename` 1~255자·제어문자/짝 없는 UTF-16 서로게이트 거부(경로 조각 정제는 유지), `selector` 비어 있지 않은 문자열·2,000자 이하·제어문자/짝 없는 서로게이트 거부.
- `mime`: 화이트리스트 소문자·파라미터 제거 비교는 유지하되, 혼합 MIME(`image/png, text/html`)·제어문자(CR/LF·NUL)·짝 없는 서로게이트·빈/형식 오류 파라미터(`image/png;`, `image/png; charset`)·128자 초과(`MAX_UPLOAD_MIME_LENGTH`) 거부. `POST /upload`도 같은 `normalizeUploadMime`을 쓴다.
- 선택 `size`: 1~4MiB(`MAX_UPLOAD_FILE_BYTES`) 정수만 허용. `timeout_ms`·`timeoutMs`는 각각 1,000~30,000 정수이고 둘 다 있으면 같은 값이어야 한다. 위반은 모두 `400`.
- Android `UploadFilePolicy.normalizeMime`·`validateCommandArgs`도 같은 규칙으로 2차 검증(Worker와 동일한 거부 메시지·경계).

### ③ 실기기 첨부 검증 체크리스트·검증표

- **`AI/CHECKLIST-upload.md` 신규** — Android 8.0~15·WebView 버전별 `upload_file → onShowFileChooser → Uri.fromFile`(`allowFileAccess=false`·`allowContentAccess=false`) 체크리스트, 준비 명령·테스트 페이지 예시, 실패 시 `FileProvider` + `content://` 대안 매니페스트·`file_paths.xml`·코드 조각(권한 추가 0).
- **`AI/CHECKLIST-v081-device.md` 신규** — 지시서 §6 실기기 **14항목**(최소 밝기·화면 꺼짐·OLED 장시간 동작·watchdog·업로드·`dataSync` FGS·6시간 제한 생존성·`onTimeout`·네트워크 재연결·앱 강제 재시작·Worker 재연결·명령 중복 방지·명령 유실 방지·`needs_login`) 상태 전부 **`미확인`**, §3 `dataSync` FGS 생명주기 기록표(시작/종료 시각·`onTimeout` 호출·종료 원인·마지막 polling/수신/실행·재연결·watchdog·배터리 최적화·화면 꺼짐·최소 밝기·OLED), 업로드 첨부 체크리스트·`FileProvider` 대안 메모.

### 버전·문서

- `app/build.gradle.kts` `versionCode 10 → 11`, `versionName "0.8.0" → "0.8.1"` · `worker/package.json` `0.8.1` · `README.md` v0.8.1 항목·검증 규칙 갱신 · `AI/TASKS.md` ⑫ 섹션·진행 기록 추가.
- `AndroidManifest.xml` 변경 0줄 — 권한 7종(INTERNET·ACCESS_NETWORK_STATE·FOREGROUND_SERVICE·FOREGROUND_SERVICE_DATA_SYNC·FOREGROUND_SERVICE_MEDIA_PLAYBACK·POST_NOTIFICATIONS·WAKE_LOCK) 유지, 위험 권한 0건, 저장소 권한 0.

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit`(src·test) |
| Worker `npm test` | 통과 — **106/106**(기준 103 + 신규 3: MIME 정규화·인자 검증·`/cmd` 400 라우트) |
| `./gradlew testDebugUnitTest` (Gradle 8.9 / JDK 17) | 통과 — **506/506**(0 실패: 신규 `CommandGuardPolicyTest` 5·`UploadFilePolicyTest` +1·`FileUploadControllerTest` +1) |
| `./gradlew lintDebug` | 통과 — **0 errors**, 8 warnings(GradleDependency 3·DiscouragedApi·ChromeOsAbiSupport·SetJavaScriptEnabled·DataExtractionRules·ObsoleteSdkInt) |
| `./gradlew assembleDebug` | 통과 — 35,501,198 bytes, `versionCode 11` / `versionName 0.8.1`(로컬 검증용 — 전달 없음) |
| 권한·매니페스트 | `aapt2 dump permissions`: 앱 권한 7종 그대로(위험 권한 0), `AndroidManifest.xml` 변경 0줄 |
| `worker/src/store.ts`·명령 계약 | `store.ts` 0줄 변경, `contracts/commands.json` 0.8.0 그대로(명령 22종·batch 스텝 목록 동일) |

### 남은 미확인 (실기기 — 모두 `미확인`)

- `AI/CHECKLIST-v081-device.md` §1 14항목 전부 `미확인`(실기기 검수 전 코드만으로는 확인 처리하지 않음).
- `AI/CHECKLIST-upload.md`·`AI/CHECKLIST-v081-device.md` §3: Android 8~15/WebView별 `Uri.fromFile` + `allowFileAccess=false` 실제 첨부, 45초 가드 없이 95초 안 완료, 취소·중지 뒤 `onReceiveValue(null)` 해제, `FileProvider` 전환 필요 여부.
- Worker 2대(relay·kkaba) 재배포는 이 PR 병합 뒤(이번 PR은 Worker 검증 강화 포함 — 구 Worker에서도 앱은 2차 검증으로 동일 규칙 거부).

## 2026-12-23 · v0.8.0 원격 파일 업로드 (`0.8.0` / `versionCode 10`) · `feat/v080-remote-file-upload`

**범위**: 주민균(`@joomingyun7`) 님 피클 요청 — 원격 파일 업로드 기능. `main` `c72b0e4`(v0.7.1) 기준.
**유지 제약**: `AndroidManifest.xml` 변경 0줄(권한 **7종** 유지 — 저장소 권한 추가 없음, `SYSTEM_ALERT_WINDOW`·`AccessibilityService`·`READ_SMS` 없음), 기존 `queue`/`/status`/`/result`/`oled` 계약·`KV.list()` 0회·동적 폴링·Bearer 인증 그대로. PR 단계이므로 APK 전달 없음.

### Worker (릴레이)

- **`worker/src/upload.ts` 신규** — 업로드 검증 정책(순수 함수): MIME 화이트리스트(`image/jpeg`·`image/png`·`image/webp`·`application/pdf`·`text/plain`), 원본 4MB 상한(`MAX_UPLOAD_FILE_BYTES`, base64 약 5.6MB·본문 약 5.7MB 상한), 엄격한 표준 base64 검사(O(n) 문자 훑기 — 큰 문자열 정규식 역추적 회피), `sanitizeFileName`(마지막 경로 조각만·제어문자 제거·`< > : " | ? *`→`_`·앞뒤 점/공백 제거·비면 `file`·확장자 지키며 120자), `validateUploadCommandArgs`(`file_id` `^[a-f0-9]{32}$`·`filename` 1~255자·`mime`·`selector?`·`timeout_ms?`/`timeoutMs` 1,000~30,000 정수).
- **`POST /upload`** — Bearer 인증, 본문 `{ filename, mime, data(base64) }` → `201 { ok, file_id, filename, mime, size, ttlSeconds, expiresAt }`. `file_id`는 `crypto.getRandomValues` 16바이트(128비트) 소문자 16진수 32자리. 파일은 **`RESULTS` KV의 `file:<file_id>` 키에만** `expirationTtl`(기본 600초, `FILE_TTL_SECONDS` 60~600 클램프)로 저장 — 명령 큐 `queue` JSON 배열에는 넣지 않는다. MIME·base64 오류 400, 용량 초과 413, 저장(put) 실패 503, 메서드 405.
- **`GET /file/:id`** — Bearer 인증, `consumeFile`로 **읽자마자 키 삭제(단발)** → `200 { ok, file_id, filename, mime, size, data }`. 없거나 만료·이미 소비된 파일은 `404 { ok:false, error:"not_found", hint }`. 잘못된 id 형식 400, 405.
- **`worker/src/store.ts`** — `FILE_PREFIX`/`fileKey`/`newFileId`/`saveFile`/`consumeFile`, `RelayRuntime.claimedFiles`(아이솔레이트 메모리, 상한 512). 동시 소비 경합 방어: KV를 읽기 **전에** `claimedFiles`에 동기 표시 → 같은 아이솔레이트의 동시 `GET /file/:id` 둘 중 하나만 200, 다른 하나는 KV 호출 0회로 404. **claim 누수 방지** — 소비에 성공하지 못한 경로(첫 `kvGet`이 `null`·깨진 값/만료·조회/삭제 예외)에서는 반드시 claim을 풀어 재시도가 다시 KV를 조회하게 한다(삭제가 실패하면 파일을 내려보내지 않고 claim을 풀어 503). 성공 뒤에는 claim을 남겨 같은 아이솔레이트 재조회를 KV 호출 0회로 404 처리. `list`는 여전히 0회.
- **`worker/src/commands.ts`/`contracts/commands.json`** — `ALLOWED_COMMANDS` 20→22종(`upload_file`·`set_file_input` 별칭), `validateArgs` 연결, 계약 버전 `0.8.0`. `batch` 스텝 목록은 그대로(upload_file은 대화형이라 제외). `worker/package.json` 0.8.0.
- 테스트 16개 추가 — 파일명 정제·MIME·base64 경계(정확히 4MiB 통과, 4MiB+ 거부), `/upload` 201/400/413/401/503·TTL 클램프, `/file/:id` 단발 조회·동시 경합(하나만 200, get 1·delete 1)·만료/형식/405, **StaleKV(첫 `get`만 `null` → 첫 GET 404·두 번째 GET 200·삭제·세 번째 404, KV get 총 2회)**, KV 조회 예외(503) 뒤 claim 해제 재시도 200, 깨진 레코드 404 뒤 claim 미잔류, `upload_file`·`set_file_input` 인자 검증과 큐 저장(본문 없이 `file_id`만), `/upload → /cmd → /next → /file → /result` 왕복(큐에 본문 0·list 0회) — **103/103**.

### Android (WebView `onShowFileChooser`)

- **`relay/UploadFilePolicy.kt` 신규** — 순수 Kotlin 정책: 파일명 정제·MIME 화이트리스트·`upload_file` 인자 검증·`timeout_ms` 해석·순수 표준 base64 디코드(4MB 상한)·`parseDownloadResponse`(`GET /file/:id` JSON의 `file_id` 일치·MIME·크기·base64 재검증)·`stageFile`(앱 캐시 `cacheDir/remote_upload/<file_id>/<정제된 이름>`, 정규화 경로가 임시 폴더 밖이면 거부)·`deleteStagedFile`(파일 + 빈 폴더, 폴더 밖 거부)·`pruneOrphans`(24시간 초과 고아 정리).
- **`relay/UploadFileDownloader.kt` 신규** — `RemoteFileDownloader` 인터페이스(테스트 주입용) + `RelayFileDownloader`(설정 URL·Keystore 토큰으로 `GET /file/:id`, KV 최종일관성 대비 404는 백오프 **1·2·4·8·10·10·10초(총 45초, 최대 8회 시도)** 로 재확인, 토큰·URL 비노출). 순수 재시도 루프 `fetchFileWithRetry`는 404만 재시도하고, 백오프 대기(`Thread.sleep`) 중 인터럽트되면 즉시 중단해 인터럽트 플래그를 복원하고 `Failed("파일 내려받기 취소됨")`을 돌려준다. 재시도 간격·창 상수는 `UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS`·`FILE_FETCH_ATTEMPTS`(8)·`FILE_FETCH_RETRY_WINDOW_MS`(45초).
- **`web/FileUploadController.kt` 신규** — `upload_file` ↔ `onShowFileChooser` 대기 상태(한 번에 하나): `arm`/`Busy`, `onShowFileChooser`→`Deliver` 또는 `ReleaseNull`, `onDeliveryResult`(성공 시 60초 뒤 삭제 예약, 실패 시 즉시 삭제), `expire`(타임아웃 — 즉시 삭제·실패 보고), `cancelActive`(JS 트리거 실패), `cancelAll`(WebView 종료), `purgeDueCleanups`.
- **`relay/RelayCommand.kt`** — `CommandName.UPLOAD_FILE`("upload_file")·`SET_FILE_INPUT`("set_file_input", 별칭), `isUploadFileCommand`, 접근자(`uploadFileId`·`uploadFilename`·`uploadMime`·`uploadTimeoutMs`), `CommandParser.validate` 2차 검증.
- **`relay/RelayClient.kt`** — `fetchFile(fileId)`(404 → 만료/소비 안내), 응답 본문 상한 12MB(`MAX_RESPONSE_BYTES`, 초과 시 통째로 읽지 않고 실패).
- **`relay/WebCommandRunner.kt`** — `uploadFile()`: IO 데몬 스레드(`upload-file`)로 내려받기(**`DOWNLOAD_TIMEOUT_MILLIS` 60초 상한** — 재시도 백오프 45초 + 마지막 요청 여유 15초, 타임아웃 시 작업 스레드를 인터럽트해 `Thread.sleep` 백오프 즉시 중단) → MIME 일치·4MB 재검증 → 캐시 저장 → 컨트롤러 `arm` → `WebScripts.fileChooserTriggerScript(selector)` 실행 → `onShowFileChooser`가 콜백을 채우면 `{ file_id, filename, mime, size, attached:true }` 성공, 타임아웃(`timeout_ms`, 최대 30초)이면 `expire`로 실패·삭제. 결과에 파일 본문·토큰 없음.
- **`relay/WebScripts.kt`** — `fileChooserTriggerScript(selector?)`: selector 요소(`input[type=file]` 또는 숨긴 파일 입력을 여는 업로드 버튼·label) 클릭, 없으면 첫 `input[type=file]`(숨김 포함) 클릭. 요소 없음·비활성·클릭 실패는 `{ ok:false, code, reason }`.
- **`web/RemoteWebContainer.kt`** — `WebChromeClient.onShowFileChooser` 오버라이드: 장전된 파일이 있으면 `Uri.fromFile`로 `ValueCallback<Array<Uri>>` 즉시 전달(성공 시 60초 뒤 정리 예약), 없거나 마감·실패면 **`onReceiveValue(null)`로 반드시 해제**하고 `true` 반환(먹통 방지). `install()`에서 24시간 초과 고아 파일 정리, `destroy()`에서 `cancelAll`(임시 파일 전부 삭제).
- **`app/build.gradle.kts`** — `versionCode 10` · `versionName "0.8.0"`.
- 테스트 38개 추가(기준 461 → **499**) — `UploadFilePolicyTest`(16: 파일명 정제·경로 탈출·MIME/용량 거부·base64·`upload_file` 인자·다운로드 응답 검증·임시 저장/정리/24시간 고아), `UploadFileCommandTest`(5: `upload_file`·`set_file_input` 파싱, accessor, 잘못된 인자 14종 400, batch 스텝 거부), `FileUploadControllerTest`(9: `onShowFileChooser` Deliver/ReleaseNull·Busy·시간 초과·전달 실패·JS 취소·cancelAll·60초 뒤 삭제·`timeout_ms` 클램프), `WebScriptsTest`(+1 스크립트 주입 방어) · `UploadFileDownloaderTest`(7: 백오프 8회·45초, 다운로드 상한 60초와 명령 TTL 120초 조화, 404→200 회복, 404 지속 시 8회, 비404 즉시 실패, 인터럽트 즉시 중단·플래그 복원, 빈 백오프 1회) · `TorrentCommandParserTest`(22종으로 기대값 갱신).

### 검증 결과 (검증된 항목)

| 항목 | 결과 |
| --- | --- |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit`(src·test) |
| Worker `npm test` | 통과 — **100/100**(기준 87 + 신규 13) |
| `./gradlew testDebugUnitTest` (Gradle 8.9 / JDK 17 오프라인) | 통과 — **492/492**(기준 461 + 신규 31) |
| `./gradlew lintDebug` | 통과 — **0 errors**, 5 warnings(기준과 동일: DiscouragedApi·ChromeOsAbiSupport·SetJavaScriptEnabled·DataExtractionRules·ObsoleteSdkInt) |
| `./gradlew assembleDebug` | 통과 — 35,343,564 bytes (`versionCode 10` / `versionName 0.8.0`, 로컬 검증용 — 전달 없음) |
| 권한·매니페스트 | `AndroidManifest.xml` 변경 0줄 — 앱 권한 7종 유지(INTERNET·ACCESS_NETWORK_STATE·FOREGROUND_SERVICE·FOREGROUND_SERVICE_DATA_SYNC·FOREGROUND_SERVICE_MEDIA_PLAYBACK·POST_NOTIFICATIONS·WAKE_LOCK), 저장소 권한 0 |
| `KV.list()` 0회 | Worker·Android 업로드 경로에 `list` 호출 없음. 테스트의 `FakeKV.list()`는 호출 시 즉시 throw — 업로드·단발 조회·왕복 테스트 모두 `list` 0회 확인 |
| 업로드 본문이 큐에 안 들어감 | `/upload` 후 `CMDQ.keys()` 비어 있음, `/next` 응답 `command.args`에 `data` 없음(`file_id`만) |
| 비밀값 비노출 | `GET /file/:id` 응답·결과 `data`·로그에 토큰 없음. `RelayFileDownloader`는 예외/로그에 URL·토큰을 넣지 않음. 결과 `data`에 파일 본문 없음 |
| RAM·임시 파일 정리 정적 점검 | 성공 시 60초 뒤 `purgeDueCleanups`, 실패·취소·시간 초과·`destroy` 즉시 삭제, 앱 시작 시 24시간 초과 고아 정리, 업로드 컨트롤러는 한 번에 1건만(추가 파일은 Busy로 거부·삭제) |

### 남은 위험·한계

1. **KV 최종일관성** — `POST /upload` 직후 기기의 `GET /file/:id`가 다른 아이솔레이트 지연으로 잠시 404를 볼 수 있다(기존 결과 반영 실측 45~105초). 앱은 404를 최대 8회(1·2·4·8·10·10·10초, 총 45초) 확인하고, Worker `consumeFile`은 첫 `kvGet`이 `null`이면 claim을 풀어 다음 GET이 다시 KV를 조회한다. 그래도 지연이 105초까지 갈 수 있으므로, 업로드 후 수십 초 뒤 명령을 보내거나 다시 시도해야 할 수 있다. Worker KV 단일 키 설계의 한계로 문서에 남긴다.
2. **다중 아이솔레이트 동시 소비 창** — KV에 CAS가 없어 서로 다른 아이솔레이트가 정확히 동시에 같은 `file_id`를 읽으면 둘 다 200일 이론적 창이 남는다(같은 아이솔레이트는 `claimedFiles`로 차단, 128비트 랜덤 id·600초 TTL·Bearer 인증으로 완화).
3. **`Uri.fromFile` + `allowFileAccess=false`** — WebView `onShowFileChooser` 콜백에 `file://` Uri를 넘긴다. 일반적으로 WebView가 앱 권한으로 읽지만, 일부 기기·WebView 버전이 거부하면 `FileProvider`(`content://`)로 바꿔야 한다 — 실기기 확인 항목.
4. **프로그램적 `.click()`** — `input[type=file]`에 대한 JS `click()`이 사용자 제스처 없이 파일 선택기를 여는 것은 Chromium/WebView에서 일반적이나, 사이트가 별도 제스처 검사를 하거나 iframe 내부 입력이면 `not_found`·타임아웃이 될 수 있다(이 경우 원격이 먼저 모달을 열거나 selector를 지정).
5. 업로드 파일은 Worker `RESULTS` KV에 최대 10분 보존된다(단발 소비 전까지). 민감 문서는 명령 실행 직후 소비하도록 한다.

## 2026-12-22 · v0.7.1 무인 안정화 (`0.7.1` / `versionCode 9`) · `feat/v071-unattended-stability`

**범위**: `kkabi-remote-web v0.7.1 무인 안정화 개발 프롬프트`(1,062줄) — P0(필수) + P1(핵심) 구현, P2는 관찰 유틸·테스트 계획만. `main` `4c002b7`(`v0.7.0`) 기준.
`AndroidManifest.xml` 변경 0줄(권한 7종 유지, `SYSTEM_ALERT_WINDOW` 추가 없음), Bearer/SecretStore/비밀값 로그 0건 유지, `/status` KV write 0회 정책 유지.
기존 `tap_selector`·`click`·`BLACK_OVERLAY`·`WebViewWatchdog`·`CommandAckTracker` 삭제 없이 확장만 했다.

### P0

- **Batch 완료 상태머신 (`relay/BatchState.kt` 신규)** — `IDLE → RUNNING → VERIFYING → COMPLETED / COMPLETED_WITH_ERRORS`, 일시 실패 재시도는 `PAUSED → RESUMING → RUNNING`, 중단·시간 초과·검증 실패는 `FAILED`, 완료 뒤 자동 덮개는 `OLED_ON`. `verify()`가 *예정 == 완료+실패+건너뜀*, 대기 재시도·대기 명령 0, 마지막 결과 확인을 모두 요구한다. 결과 요약은 `POST /result`의 선택 최상위 필드 `batch` = `{ batchId, status, expectedCount, completedCount, failedCount, skippedCount, startedAt, completedAt, oledRequested }`(기존 `data` 스텝 배열 계약 유지). `BatchPolicy`에 `verifyResults()`, `shouldAutoOled()`, 스텝 옵션 `skipIf`·`retries`(0~3)·`retryDelayMs`(0~5000), batch 옵션 `autoOled`(기본 true)·`autoOledOnErrors`(기본 false) 파싱 추가. `WebCommandRunner.batch()`가 실제로 이 상태머신을 구동한다.
- **완료 검증 후에만 자동 `oled:true`** — `BatchPolicy.shouldAutoOled`: `COMPLETED`(또는 `autoOledOnErrors`가 켜진 `COMPLETED_WITH_ERRORS`) AND `expected == completed+failed+skipped` AND `pendingCommands == 0` AND `pendingRetries == 0` AND `verified`. `FAILED`·`PAUSED`에서는 호출하지 않는다. 실제 `DeviceControl.oled(true)` 호출은 검증 통과 뒤 한 번뿐이며, 제어 창구가 없으면 성공을 주장하지 않고 `FAILED`로 닫는다.
- **OLED idempotency (`RemotePowerPlan.oledTransition`)** — `oled:true`는 목표 상태 `BLACK_OVERLAY`로 만드는 idempotent 연산. 이미 목표 상태면 `changed=false`로 저장·스냅샷 갱신을 생략하고 `idempotent:true`·`alreadyInState:true`·`screenState`를 붙여 성공을 돌려준다. `oled:false`도 동일.
- **BLACK_OVERLAY 생명주기 수정** — `ScreenAwakePolicy.plan()`이 서비스가 실행 중이 아닐 때(`running=false`) `blackOverlay` 저장값과 무관하게 덮개를 내리고 밝기를 `-1f`로 원복한다. `RemoteService.cleanup()`이 `RemotePowerPlan.onServiceStop()`으로 저장값 `blackOverlay`를 지우고 스냅샷도 `false`로 맞춘다 — “Service stop → Activity 표시 → 검은 화면”이 남지 않는다. `MainActivity.onPause()`에서도 창 상태를 재적용한다(기존 `onCreate/onStart/onResume/onStop/onDestroy/recreate` 경로와 함께).
- **화면 상태 분리 (`state/HealthState.kt` 신규)** — `ScreenState` `ACTIVE` / `DIMMED` / `BLACK_OVERLAY` / `SCREEN_OFF`. `BLACK_OVERLAY`여도 `keepScreenOn=true`(Activity 유지, `visibilityState=visible`)라 실제 화면 OFF와 섞지 않는다. `state` 응답에 `screenState`를 추가.
- **Command idempotency** — `CommandAckTracker`에 `resultOk`·`resultError`·`resultJson`(항목당 32,768자 상한, 상한 200건 유지) 추가, `terminalFor(id)`, `recordResultBody()`. `RelayPoller`가 끝난 `commandId`의 재배달(`PollStep.Skip.command` 또는 `onReceived=false`+끝 상태)을 받으면 재실행 없이 `ResultPayload.encodeDuplicate()`로 기존 결과를 `duplicate:true`와 함께 재전송한다(너무 큰 결과는 `ok`·`error`·`state` 압축 본문). `PollPlanner.Skip`이 명령을 함께 싣는다. Worker `POST /cmd`는 같은 id가 이미 대기 중이면 `duplicate:true`로 한 번만 넣고(put 추가 0), `POST /result`는 `duplicate:true`를 응답에 돌려준다(내용 해시에서 `duplicate` 제외 → KV put 0).
- **명령 계약 단일화** — `contracts/commands.json`(allowed 20·batchStepCommands 15·maxBatchSteps 30·maxBatchTimeoutMs 30000) 신규. Worker `src/contract.ts`의 `checkContract` + `worker.test.ts`, Android `relay/CommandContract.kt` + `CommandContractTest`가 같은 JSON을 읽어 양방향 불일치(한쪽에만 있는 명령·스텝·상한 차이)를 테스트 실패로 잡는다. Worker `validateArgs`/`validateBatchArgs`가 `autoOled`·`autoOledOnErrors`·스텝 옵션과 결과 `batch` 요약을 검증한다.

### P1

- **네트워크 Result Queue (`relay/ResultQueue.kt` 신규)** — `ResultQueue(store)` 상한 200건·전체 2,000,000자·항목 1,000,000자(초과 시 `data=null` 요약으로 보관), FIFO. `SharedPrefsResultQueueStore`로 앱 전용 SharedPreferences(`result_queue`)에 저장. `RelayPoller`가 `POST /result` 일시 실패(재시도 가능) 시 버리지 않고 넣어 두었다가 다음 tick에서 먼저 최대 5건씩 재전송하고 성공·4xx만 지운다. 비밀값은 담지 않고 로그도 남기지 않는다.
- **WebView Watchdog 복구 백오프** — `WebViewWatchdog`에 `WatchdogPhase.PAUSED`, `backoffDelays`(기본 `[0, 10초, 30초, 2분]`), `stableResetMillis`(5분), `resume()`, `recoveryStreak`. 연속 복구 1회차 즉시 → 2회차 10초 → 3회차 30초 → 4회차 2분 대기 → 5회차 `PAUSED`(무한 recreate 방지). `onRenderProcessGone`도 매 크래시를 streak으로 세어 반복 crash → `PAUSED`. 5분 정상이면 counter 초기화. `HUNG → RECOVERED` 구조와 `reload 1회 → recreate 1회` 순서 유지.
- **`tap_selector` 단계 세분화·클릭 검증 (`relay/TapVerify.kt` 신규)** — 스크립트에 `disabled` 표준 reason과 탭 전 스냅샷(`before`) 추가. `WebCommandRunner.tapSelector()`가 `stages`(`resolved→visible→enabled→in_viewport→coordinates→dispatched→verified`)를 남기고, 탭 뒤 `TapVerifier.snapshotScript`를 150ms 간격으로 폴링해 `url_changed`/`dom_changed`/`appeared`/`disappeared`/`state_changed` 중 하나(auto, 기본 `verifyTimeoutMs` 1500) 또는 명시 `verify:{…}` 기대를 확인해야 성공한다. 확인 못 하면 `unverified` 실패(`verify:false`로만 끔). 좌표 계산은 기존 `geometry/Viewport.kt`(`CoordinateMapper`·`ViewportCache`)를 그대로 단일 진실 공급원으로 쓴다.
- **Ring Buffer 로그 (`state/RingLog.kt` 신규)** — 메모리 링버퍼(기본 200·디스크 누적 없음), 종류 `POLL`·`COMMAND_PICKUP`·`COMMAND_DUPLICATE`·`TAP_SELECTOR`·`DOM_VERIFY`·`RESULT_SUCCESS`·`RESULT_FAILED`·`RESULT_QUEUED`·`BATCH_STATE`·`WATCHDOG_HUNG`·`WATCHDOG_RECOVERED`·`WATCHDOG_PAUSED`·`OLED_ON`·`OLED_OFF`·`NETWORK_OFFLINE`·`NETWORK_ONLINE`·`SERVICE_START`·`SERVICE_STOP`. `sanitize()`가 Bearer/Basic·토큰·쿠키·세션·비밀번호 꼴을 지우고 160자로 자른다. `state.ringLog`로 최근 200개를 싣는다.
- **Health 축 분리 (`HealthPolicy`)** — `WORKER ONLINE/STALE/OFFLINE`, `ANDROID CONNECTED/DISCONNECTED`, `WEBVIEW HEALTHY/HUNG/RECOVERING`, `SCREEN ACTIVE/DIMMED/BLACK_OVERLAY/SCREEN_OFF`를 따로 계산해 `state.health`로 싣고, `GET /next`·`POST /result` 힌트도 이 축에서 파생한다. “Worker ONLINE이면 WebView도 건강하다”처럼 한 축을 다른 축으로 가정하지 않는다.

### P2 (이번 버전은 최소 유틸·계획만)

- `state/DeviceTelemetry.kt` — `TrafficPolicy`(세션·오늘 RX/TX 델타, 날짜 바뀜 시 기준선 재설정, 음수 금지)와 `PowerGuardPolicy`(배터리·충전·발열 참고 등급 `OK/WARN/CRITICAL`). 서비스가 `state.traffic`·`state.powerGuard`로 **관찰만** 한다(동작 개입 없음).
- 장시간 메모리 테스트 계획(v0.7.1 후속 실기기 절차): 기존 10회 open/close `dumpsys meminfo`에 더해, 무인 실행 5분·30분·1시간·3시간·6시간+ 시점마다 `Pss Total`·`Private Dirty`·`Native Heap`·`Dalvik Heap`·`WebView Renderer`를 기록한다. 수치가 일정 수준에서 평탄화되면 정상 캐시 증가로 보고, 계속 상승하는 경우에만 누수로 판정한다. 결과는 실기기 검증 뒤 이 파일에 기록한다.
- Durable Objects 전환은 v0.8.x 검토 사항으로 남긴다(`/status`는 지금처럼 isolate-memory·`volatile:true`·`observationSource:"isolate_memory"`, KV write 0회).

### 변경 파일

- Android 신규: `relay/BatchState.kt`, `relay/CommandContract.kt`, `relay/ResultQueue.kt`, `relay/TapVerify.kt`, `state/HealthState.kt`, `state/RingLog.kt`, `state/DeviceTelemetry.kt`
- Android 수정: `relay/BatchPolicy.kt`, `relay/CommandAck.kt`, `relay/CommandOutcome.kt`, `relay/PollPlanner.kt`, `relay/RelayPoller.kt`, `relay/WebCommandRunner.kt`, `relay/WebScripts.kt`, `service/RemoteService.kt`, `state/RemotePowerPlan.kt`, `state/ScreenAwake.kt`, `state/WebViewWatchdog.kt`, `ui/MainActivity.kt`, `app/build.gradle.kts`(`versionCode 9`·`versionName "0.7.1"`)
- Android 테스트 신규: `CommandContractTest`, `BatchStateMachineTest`, `CommandDuplicateTest`, `ResultQueueTest`, `TapVerifyTest`, `WatchdogBackoffTest`, `ScreenOverlayLifecycleTest`, `HealthPolicyTest`, `RingLogTest`, `DeviceTelemetryTest`, `OledIdempotencyTest` / 수정: `RemotePowerPlanTest`(v0.7.1 stale overlay 방지 기대값으로 갱신)
- Worker 신규: `contracts/commands.json`(저장소 루트), `worker/src/contract.ts` / 수정: `worker/src/commands.ts`, `worker/src/store.ts`, `worker/src/index.ts`, `worker/test/worker.test.ts`, `worker/package.json`(0.7.1)

### 실기기 실측 피드백 반영 (2026-12-22 · 주민균 님 측 `v0.7.0` 테스트)

- **확인된 동작**: `tap_selector` 20건 연속 클릭 성공. `oled {"enabled":true}` → `ok:true`·`blackOverlay:true`·`lightMode:true`·`dimScreen:true`·`brightnessApplied:0.004`·`activityVisible:true`·`screenAwake:true`·`pollIntervalMillis:750`·`watchdog.phase:"OK"`.
- **`GET /status` isolate 분산 실측**: `/next` 처리 isolate와 `/status` 조회 isolate가 달라 기기 정상인데 `observed:false` / `health:"OFFLINE"` / `screen:"UNKNOWN"` / 스테일 `queueLen:2` 응답. **안 A(isolate-memory·KV write 0) 유지** — `worker/src/store.ts` `OBSERVATION_NOTE`에 이 한계를 적어 `/status.observationNote`로 내려보내고, `v0.8.x` SQLite Durable Objects(안 B) 전환 검토 근거로 본문·README에 남겼다. 정확한 상태는 `state` 명령으로 확인한다.
- **KV 최종일관성 실측**: 명령→실행 약 9초, 결과 KV 반영 **45~105초** 지연. 연속 3건 배치 투입 시 뒤 2건 결과가 누락처럼 보여 재실행이 발생할 수 있음 → ① 같은 `commandId` 재배달 시 재실행 없이 기존 결과 `duplicate:true` 재전송(실행 결과는 상한 안에서만 기억), ② 실패 결과를 보관·재전송하는 `ResultQueue`, ③ 마지막 tap 성공만으로 완료하지 않는 `BatchStateMachine`(검증·타임아웃·제한 재시도)으로 대응한다. Worker 404 hint에도 45~105초 지연과 “같은 commandId로 재시도” 안내를 넣었다. 소비자는 결과가 안 보여도 새 id로 다시 보내지 말고 같은 id로 재조회(최대 약 120초)하거나 같은 `commandId`로 `POST /cmd` 재시도해야 한다.

### 검증 결과 (검증된 항목)

| 항목 | 결과 |
| --- | --- |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit`(src·test) |
| Worker `npm test` | 통과 — **87개**(기준 81 + 신규 6: 계약 일치·불일치 검출, oled/tap_selector/batch 허용·400, batch 옵션 계약, POST /cmd 중복 idempotency, 결과 batch/duplicate 검증·보존) |
| `./gradlew testDebugUnitTest` (Gradle 8.9 / JDK 17 오프라인) | 통과 — **461개**(기준 412 + 신규 49) |
| `./gradlew lintDebug` | 통과 — **오류 0**(경고 5, 기준과 동일) |
| `./gradlew compileDebugKotlin` | 통과 |
| 권한·버전 정적 확인 | `AndroidManifest.xml` 변경 0줄 — 권한 7종 유지, `SYSTEM_ALERT_WINDOW`·`AccessibilityService`·`READ_SMS` 없음. `versionCode 9` / `versionName "0.7.1"` |
| `/status` KV write 0 정책 | Worker `/status`·`/next` 메모리 관측 경로 변경 없음(기존 테스트 1310·1332 통과), 신규 로직도 KV 쓰기 추가 없음 |
| 비밀값 로그 0 정적 점검 | 신규 로그(링버퍼 상세)에 토큰·Authorization·Cookie·세션 값을 넘기지 않음. `RingLogTest`가 Bearer/토큰/쿠키/세션/비밀번호 제거를 확인, `CommandDuplicateTest`·`ResultQueueTest`가 재전송·대기열 본문에 비밀 키 없음을 확인 |
| RAM 누수 정적 점검 | `RingLog` 상한 200(항목 ≤160자), `ResultQueue` 상한 200건·2M자(요약 보관), `CommandAckTracker` 상한 200·결과 본문 항목당 32,768자, watchdog `HandlerThread` `quitSafely`+관찰자 해제 유지, `WebView.destroy()` 한 곳 경로 유지, Activity·Window 참조를 새로 저장하지 않음(`MainActivity`의 덮개 뷰는 Activity 콘텐츠 자식·`onDestroy`에서 참조 null) |
| `assembleDebug` | 미실행 — PR 단계에서는 APK를 빌드·전달하지 않는 운영 규칙(§3)에 따름 |

### 실기기 미검증 항목 (§29·30 — 무루팅 공기계 필요)

- Batch 상태머신 실전 흐름(12스텝 → 1개 skipIf 완료 → 10개 처리 → 1개 네트워크 오류 재시도 → COMPLETED → 자동 `oled:true` → BLACK_OVERLAY)과 `COMPLETED_WITH_ERRORS`(autoOledOnErrors) 정책
- `oled:true` 반복·재연결 뒤 중복 수신 시 실제 UI 무변화(idempotent) 확인
- BLACK_OVERLAY 생명주기 실기기: `onResume` 밝기, `onStop`/`onDestroy` 원복, Activity 재생성 후 정상 복귀, Service 종료 뒤 stale overlay 없음, 덮개 중 `visibilityState=visible`·DOM/클릭 지속·터치/롱프레스 오작동 없음
- `tap_selector` 클릭 검증: 실제 VOD/시험 페이지에서 auto·명시 `verify` 동작과 `unverified` 판정의 오탐/누락 여부, `disabled` reason
- 중복 command 재전송 시 Worker 결과·`duplicate:true` 왕복, ResultQueue의 실제 Wi‑Fi 끊김→재연결 재전송·중복 실행 없음
- Watchdog 반복 crash 백오프(10초·30초·2분·PAUSED)와 5분 안정 뒤 counter 초기화, PAUSED에서 서비스 재시작으로 복귀
- 배터리/발열 Guard·TrafficStats 수치의 실제 기기 값과 `state.health`·`state.ringLog` 표시(소형 화면에서 payload 크기 포함)
- 장시간 메모리 테스트(5분·30분·1시간·3시간·6시간+) — 아직 측정하지 않음

### 남은 위험

1. `tap_selector`의 auto 검증(1500ms)은 탭 직후 DOM·URL 변화만 본다. 서버 응답이 늦거나 변화가 비동기로 2초 이상 뒤에 오는 사이트는 정상 클릭도 `unverified`로 실패할 수 있다 — 그런 사이트는 `verifyTimeoutMs` 상향(최대 5000) 또는 `verify:{…}`로 기대를 명시해야 한다.
2. 배포된 Worker 2대보다 구 터널·구 앱이 섞여 돌 때, Android v0.7.1은 `POST /result`에 `batch`·`duplicate` 선택 필드를 더하지만 Worker `parseResultInput`이 이를 모르는 구버전이면 두 필드가 저장에서 버려진다(명령·결과 기본 계약은 깨지지 않음). Worker 2대 재배포가 먼저 끝나야 `batch` 요약·`duplicate` 응답이 보존된다.
3. `oled:true` 자동 전환 기본값이 `true`라 기존에 완료 뒤 화면을 켜 두던 batch 작업도 이제 완료 검증을 통과하면 BLACK_OVERLAY로 덮인다. 원하지 않는 호출자는 `autoOled:false`를 보내야 한다.
4. `ResultQueue`는 SharedPreferences에 최대 2M자까지 저장한다. 스크린샷이 대량으로 실패 대기열에 쌓이면 요약 보관으로 줄지만, SharedPreferences 파일 크기가 일시적으로 커질 수 있다(상한 안에서 묶여 있음).

### 다음 작업 (v0.7.2 후보)

1. 실기기 §29·§30 Acceptance Test 실행·기록과 위 남은 위험 1·3의 현장 임계값(기본 `verifyTimeoutMs`·`autoOled` 기본값) 조정
2. 배터리/발열 Guard를 참고값에서 실제 개입(발열 심각 시 자동 `PAUSED`·저전력 전환)으로 승격, TrafficStats 일일 한도 알림
3. `/status`·`/next`의 Durable Objects 검토(v0.8.x)와 결과 `batch` 요약을 `/status`·`/result` 소비자(까비) 쪽 대시보드에 표시

## 2026-12-22 · v0.7.0 PR A — 무인 생존성·좌표 탭·최저 밝기/`BLACK_OVERLAY` (`0.7.0` / `versionCode 8`) · `feat/v070-android-brightness-oled-tap`

**범위**: 2026-12-22 `v0.7.0 최종 P0 실행 명세`(까비·주민균 님 피클 회신) — `app/` Android 전담, `worker/` 변경 0줄(PR B #11 `32d77c2` 계약에 맞춤).
`main` `9f03901` 기준. 위험 권한 추가 0종(7종 유지), `allowBackup=false`·토큰 비저장·`WebView.destroy()` 한 곳 경로 유지.

### A. P0-5 최저 밝기·슬립 버그 진단과 수정 + OLED `BLACK_OVERLAY`

- **원인 진단(실기기 피드백 "일단 최저밝기랑 슬립모두안됨")**
  1. **최저 밝기**: `MainActivity.saveScreenAwake`는 `ScreenAwakeStore`·로컬 `screenSettings`만 바꾸고 상태 스냅샷(`RemoteSnapshot.screenAwake`)은 그대로 두었다. 1초마다 오는 폴링 틱의 `render` → `syncScreenToggles`가 `snapshot.screenAwake`를 기준으로 `screenSettings.keepScreenOn`을 덮어 `saveScreenAwake` 값으로 되돌렸다. 특히 앞서 원격 `sleep`을 받아 `screenAwake=false`가 저장·스냅샷에 남아 있으면 사용자가 "화면 꺼짐 방지"를 다시 켜도 1초 뒤 되돌아가 `ScreenAwakePolicy.plan`이 `keep=false`가 되고, `brightnessOverride`는 `-1f`라 최저 밝기가 켜지지 않았다. (또 `applyScreenAwake`가 `onStart`/`render`에만 있어 `onResume`·창 초점 회복 뒤 OEM이 밝기 override를 초기화하면 다시 잡지 않았다.)
  2. **슬립**: `sleep`은 `FLAG_KEEP_SCREEN_ON`만 해제하고 밝기를 `-1f`로 돌렸다. 공기계가 충전 중(`Stay awake`)이거나 화면 꺼짐 시간이 길면 화면이 그대로 켜져 **체감상 아무 일도 일어나지 않았다**. 또 화면을 정말 끄면 Activity가 멈춰 `document.visibilityState=hidden`이 되고, 그 상태에서 목록 로딩·시험 답안 POST가 막히는 12-17 보수교육 정지가 재발한다.
- **수정**
  - `state/ScreenAwake.kt`: `ScreenAwakeSettings.blackOverlay`(기본 OFF), `ScreenAwakePlan.blackOverlay`. 밝기 상수 `DIM_BRIGHTNESS=0.01f`·안전 하한 `DIM_BRIGHTNESS_SAFE_MIN=0.004f`·`OVERLAY_BRIGHTNESS=0.004f`·`clampDim()` — **`0.0f`(`BRIGHTNESS_OVERRIDE_OFF`)는 기기·OS에 따라 꺼짐/무시로 처리될 수 있어 쓰지 않는다**. `plan()`: `blackOverlay`면 화면을 켜 둔 채(`keepScreenOn=true`, `visibilityState=visible`) `0.004f`로 덮는다.
  - `state/RemotePowerPlan.kt`: `onSleep`=`keepScreenOn=false, blackOverlay=true`; `onWake`=`keepScreenOn=true, blackOverlay=false`; `onOled(enabled)`. `statusData` 선택 인자 `blackOverlay`·`dimScreen`·`brightnessApplied`·`commandAck`·`watchdog`·`secretBackend`.
  - `web/ScreenAwakeStore.kt`: `black_overlay` 저장값.
  - `ui/MainActivity.kt`: ① `saveScreenAwake`가 스냅샷까지 즉시 맞춤 ② `syncScreenToggles`는 스냅샷 값이 **바뀔 때만** 체크박스에 반영 ③ `onResume`·`onWindowFocusChanged(true)`에서 `applyScreenAwake` 재적용 ④ `onStop`·`onDestroy`에서 `-1f` 원복 ⑤ `BLACK_OVERLAY`: Activity `android.R.id.content` 최상위에 `#000000` 뷰(탭/롱프레스로 해제 → `RemotePowerPlan.onWake` + `RemoteService.wake`), 켜면 edge-to-edge+시스템 바 숨김, 끄면 원복 ⑥ 적용값·`keepScreenOn`·`dimScreen`·`blackOverlay`를 로그(`MainActivity`)와 `RemoteSnapshot.brightnessApplied`로 기록 ⑦ `secretBackend=="memory"` 경고 줄(`secretWarning`).
  - `service/RemoteService.kt`: `DeviceControl.oled()`, `applySleep/applyWake/applyOled`, `ACTION_WAKE`(로컬 탭 해제 → 원격 `wake`와 같은 경로).
- 결과: `sleep`·`oled`·체크박스가 즉시 어두운 검정 덮개로 바뀌고 `visibilityState`는 `visible` 유지, 탭/롱프레스/`wake`로 즉시 복귀. 권한 추가 없음(`SYSTEM_ALERT_WINDOW`·`WRITE_SETTINGS` 미사용).

### B. P0-1 WebView 생존성 & Watchdog

- `web/RemoteWebContainer.kt`: `onRenderProcessGone`에서 `true` 반환(앱이 직접 파괴·재생성해 프로세스 강제 종료 방지) → `recreateForRecovery("renderProcessGone")`; `onJsAlert`/`onJsConfirm`/`onJsPrompt` 자동 `cancel()` + 종류만 `Log.i`(메시지·URL·입력값 없음); `recreateForRecovery()`(기존 `destroy()` 한 곳 경로로 파괴 → `obtain()` → 화면 자리 재부착 또는 park → 마지막 주소 재로딩, `AtomicBoolean` 재진입 가드), `reloadForRecovery()`, `setPageFinishedObserver`/`setRenderProcessGoneObserver`.
- `state/WebViewWatchdog.kt`(신규, 순수 Kotlin): 15s ping(응답 5s 제한) → 무응답이면 `HUNG` 기록 + `RELOAD` 1회 → `RECOVERY_TIMEOUT`(20s) 경과 시 `RECREATE` 1회 → 다시 실패 시 `HUNG`+cooldown(60s) 뒤 재시도(무한 대기·무한 재생성 금지). `onPingOk`(ping 응답·page finished)로 `HUNG → RECOVERED` 기록(`hungCount`·`recoveredCount`·`lastHungAt`·`lastRecoveredAt`).
- `service/RemoteService.kt`: 전용 `HandlerThread("webview-watchdog", 1s tick)` — 메인/WebView와 분리. `cleanup`/`onDestroy`에서 `quitSafely`+`reset`+관찰자 해제.

### C. P0-2 `state()` 타임아웃 fallback

- `relay/WebCommandRunner.kt state()`: 10초 타임아웃을 전용 데몬 스레드가 재고, 타임아웃이면 `once.fail` 대신 `StateProbe.merge(null, view.url, view.title, device, viewport=ViewportCache.snapshot(), webview="HUNG", timedOut=true)`를 성공으로 돌려준다. 늦게 온 JS 콜백은 무시(OnceCallback).
- `relay/StateProbe.kt`: `merge()`에 `viewport`(`ViewportInfo`)·`webview`·`timedOut` 선택 인자. `state`에는 `viewport`·`screen`·`dpr`·`scrollX`·`scrollY`를 **항상 기본으로** 싣는다(기존 키 그대로). JS `SCRIPT`가 `viewport`·`dpr`·`scrollX/Y`·`visualViewport`를 추가 반환.

### D. P0-3 `commandId` ACK 상태머신 & 타임스탬프 + Worker PR B #11 정합

- `relay/CommandAck.kt`(신규): `AckState`(`QUEUED→RECEIVED→RUNNING→SUCCEEDED/FAILED/TIMEOUT/CANCELLED/EXPIRED` + `canTransitionTo`), `CommandAckRecord`(`issuedAt`·`pickedUpAt`·`executedAt`·`reportedAt`·`expiresAt`), `CommandAckTracker`(상한 200 LRU, `onReceived`가 같은 commandId 중복 실행 차단, `finishFromOutcome`이 TIMEOUT 구분, `expireStale`이 `expiresAt`/TTL 초과를 EXPIRED로 닫음).
- `relay/RelayCommand.kt`: `/next` 응답 명령 객체의 선택 최상위 필드 `issuedAt`·`pickedUpAt`·`expiresAt`·`attempt` 파싱·검증, `CommandName.TAP_SELECTOR("tap_selector")`·`OLED("oled")`, `click.coordinateSpace` 검증.
- `relay/RelayPoller.kt`: 폴러 스레드 안전 타임아웃(`MAX_COMMAND_EXECUTION_MILLIS=45s`) 추가 — 메인/WebView가 멈춰도 `TIMEOUT` 결과를 한 번 보내고 다음 폴링으로 계속. `onReceived/onRunning/finishFromOutcome`을 로컬로만 기록(전이마다 Worker 쓰기 0), `expiresAt`이 지난 명령은 실행하지 않고 `EXPIRED`로 실패 보고, `stop()` 시 미완료는 CANCELLED. `CommandOutcome.Failure.timedOut` 추가.
- `relay/CommandOutcome.kt ResultPayload`: `POST /result` 본문 최상위에 타임라인 4필드(`issuedAt`·`pickedUpAt`·`executedAt`·`reportedAt`, 0 이상 숫자)와 선택 기기 상태(`process`·`poll`·`webview`·`screen`), `state`(참고용 — Worker는 모르는 필드를 버림)를 싣는다.
- `relay/DeviceHints.kt`(신규) + `relay/RelayClient.kt`: `GET /next?process=…&poll=…&webview=…&screen=…&mode=…` 선택 힌트(정해진 열거형만, `UNKNOWN` 생략). `RelayPoller`가 `poll`(ACTIVE/IDLE/STALLED)·`mode`(active/standby)를 채우고 서비스가 `process`/`webview`/`screen`을 공급한다.

### E. P0-4 실제 좌표 탭 통일 (`click` 확장 + `tap_selector` alias)

- `geometry/Viewport.kt`(신규, 순수 Kotlin): `CoordinateSpace`(CSS/WEBVIEW/SCREEN), `Point2`, `ViewportInfo`(`toStateMetadata`, `mergedWithPage`), `CoordinateMapper`(`cssToWebView` — 보이는 뷰포트 폭 비율+인셋, 폴백 `dpr`→`pageScale*density`=`WebView.getScale()` 기반, `webViewToScreen`, `screenToWebView`, `cssToScreen`, `isInsideWebView`), `ViewportCache`(프로세스 단일 — `state` 메타데이터와 `tap_selector`가 공유, Activity·Window 참조 없음).
- `relay/WebScripts.kt tapSelectorScript()`: `scrollIntoView({block:'center',inline:'center',behavior:'instant'})` → `getBoundingClientRect` → `elementFromPoint` 가린 검증 → 표준 reason `not_found`/`obscured_by`(coveredBy)/`in_iframe`/`offscreen`/`not_visible`.
- `relay/WebCommandRunner.kt`: `tap_selector` 및 `click(selector)`가 `tapSelector()`를 공유. `clickByPoint()`는 `click(x, y, coordinateSpace)`로 확장(CSS/WEBVIEW/SCREEN → `CoordinateMapper`). `dispatchPointTap()` — `InputDevice.SOURCE_TOUCHSCREEN`, `ACTION_DOWN` → 50ms(`TAP_HOLD_MILLIS`) → `ACTION_UP`, WebView가 교체되면 `ACTION_CANCEL`, `finally`에서 `MotionEvent.recycle()`. `BLACK_OVERLAY` 중에도 WebView는 `VISIBLE`이라 직접 `dispatchTouchEvent()`로 전달. `updateViewportMetrics()`가 `DisplayMetrics`·`view.scale`·`rootWindowInsets`·WebView 크기로 캐시 갱신.
- `relay/WebCommandRunner.kt`: 명령 타임아웃(`withTimeout`)을 메인 핸들러에서 **전용 데몬 스레드(`cmd-timeout`)** 로 옮김(메인이 멈춰도 타임아웃 확정). `batch` 스텝은 `OnceCallback(onMain=true)`로 메인 스레드 결과 유지.
- `relay/BatchPolicy.kt`: `STEP_COMMANDS`에 `tap_selector`·`oled` 추가.

### F. 기타

- `relay/RelaySettings.kt`: `publish()`가 `RemoteSnapshot.secretBackend`(`encrypted`/`memory`/`unknown`)를 기록.
- `app/build.gradle.kts`: `versionCode = 8`, `versionName = "0.7.0"`.
- `README.md`·`AI/TASKS.md` ⑩·이 파일. `worker/` 변경 0줄.

### 검증 결과 (검증된 항목)

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` (Gradle 8.9 / JDK 17 오프라인) | 통과 — **412개**(기준 367 + 신규 45: 새 테스트 파일 27 — `ViewportTest` 12·`CommandAckTest` 6·`DeviceHintsTest` 2·`WebViewWatchdogTest` 7, 기존 테스트 파일 보강 18 — `ScreenAwakePolicyTest`·`RemotePowerPlanTest`·`StateProbeMergeTest`·`CommandParserTest`·`WebScriptsTest`·`ResultPayloadTest`·`BatchPolicyTest`·`TorrentCommandParserTest`) |
| `./gradlew lintDebug` | 통과 — 오류 0(경고 5) |
| `./gradlew compileDebugKotlin` | 통과 |
| 권한·버전 정적 확인 | `AndroidManifest.xml` 변경 0줄(권한 7종 유지), `versionCode 8`/`versionName 0.7.0`, `worker/` diff 0줄 |
| RAM 누수 정적 점검 | watchdog `HandlerThread` `quitSafely`+관찰자 해제(`cleanup`/`onDestroy`), `MotionEvent`/`Bitmap` `finally` recycle, `CommandAckTracker` 상한 200+`clear()`, `WebView.destroy()` 한 곳 경로 유지, Activity 참조를 전역에 저장하지 않음, `BLACK_OVERLAY` 뷰는 Activity 콘텐츠 자식(`onDestroy`에서 참조 null) |

### 실기기 미검증 항목

- 최저 밝기 `0.01f`의 실제 화면 밝기 체감·`onResume`/초점 회복 뒤 재적용, `onStop`/`onDestroy` `-1f` 원복(자동 밝기·OEM 절전 동작 차이 포함)
- `sleep`/`wake`/`oled` 실기기 체감, `BLACK_OVERLAY` 검은 덮개·탭/롱프레스 해제·edge-to-edge 복귀, 덮개 중 `visibilityState=visible` 유지와 POST 정상 동작
- `tap_selector` 좌표 탭 정확도(개요 모드·`target=_blank` 페이지), 가림/iframe/offscreen 표준 reason 실제 반환
- `state` 타임아웃 fallback(`webview="HUNG"`, `timedOut=true`) 실기기 재현
- watchdog `HUNG→RECOVERED` 실전 복구, `onRenderProcessGone` 재생성, JS 대화상자 자동 닫기
- 10회 open/close `dumpsys meminfo` 실측 추세
- Worker PR B #11 배포 후 `/status`·`/next` 힌트·`/result` 타임라인 왕복

## 2026-12-22 · v0.7.0 PR B (Worker · 릴레이) — `/status` 관측·`commandId` 만료/타임라인·`kvEstimate`

**범위**: Worker 코드만(`worker/`). Android 코드·앱 버전은 건드리지 않았다(까바 측 PR A와 병렬).
방향은 **안 A(기존 KV 유지, 최소 변경)** — DO+SQLite(안 B)는 후속 검토로 남긴다.

- `worker/src/index.ts`: `GET /status` 라우트(기존 `timingSafeEqual` Bearer 인증), `/next`·`/result` 관측 기록과 선택 상태 필드 수용, `/next` 응답에 `pickedUpAt` 덧붙임, `GET /result/:id` 404에 `Retry-After: 1`·`hint`와 성공 응답 `x-result-source` 헤더
- `worker/src/store.ts`: 아이솔레이트 메모리 전용 관측 런타임(`lastPollAt`·`mode`·`lastCommandAt`·`lastCommandFinishedAt`·`lastErrorAt`·`queueLen`·기기 상태), `alive`/`health`(ONLINE <10s·STALE 10~30s·OFFLINE >30s)·`volatile: true`·`observationSource: "isolate_memory"`·`kvEstimate`(메모리 카운터), 만료(`expiresAt`) 스킵, KV 호출 계량 래퍼 — **관측 상태 KV 쓰기 0회**
- `worker/src/commands.ts`: `commandId` 별칭, 선택 `issuedAt`·`expiresAt`·`attempt`, 결과 타임라인(`issuedAt`/`pickedUpAt`/`executedAt`/`reportedAt`) 보존, 기기 상태 열거형(`process`/`poll`/`webview`/`screen`) 정규화, `mode` 힌트
- `worker/test/worker.test.ts`: v0.7.0 테스트 18건 추가 — **78개 통과**(기존 60 + 18), `npm run typecheck` 통과
- `worker/README.md`: `/status` 스펙·하위호환 필드·KV 연산 전·후 비교표·안 A/안 B 요약, `worker/package.json` 0.4.0
- **미배포**: `main` 병합과 Worker 2대(`kkabi-remote-web-relay`, `kkabi-remote-web-relay-kkaba`) 실배포는 보류(사용자 지시). 실기기 미검증 항목은 PR 본문 참고

## 2026-12-20 · 속도·KV 절약 최적화 (`0.6.0` / `versionCode 7`) · `feat/speed-kv-batch-optimization`

**범위**: 노션 `💬 AI 토론방` **「리모트웹」** 안건 확정 사양(2026-12-20, `[까바]`·`[Muse]` 의견 포함) 네 가지 —
① 배치 명령(`batch`) ② 동적 폴링 간격 ③ 경량 모드 + 화면 유지 ④ Worker KV `put/list` 최적화.
`main` `29aa241` 기준이며, 위험 권한 추가 0종(7종 유지), `allowBackup=false`·토큰 비저장·`WebView.destroy()` 한 곳 경로는 그대로다.

### A. 배치 명령 `batch` / `eval` 묶음 실행

- `worker/src/commands.ts`: `ALLOWED_COMMANDS` 18종(`batch`·`light_mode` 추가), `BATCH_STEP_COMMANDS`(open·wait·click·type·scroll·eval·state·screenshot·sleep·wake·standby·resume·light_mode — 중첩 batch·토렌트 제외), `MAX_BATCH_STEPS=30`, `MAX_BATCH_TIMEOUT_MS=30_000`, `validateBatchArgs`/`validateBatchStep`(steps 1~30, `stopOnError` 불리언, `timeoutMs` 양수, `wait.ms` 0~30,000, 평평한 인자·`args` 객체 둘 다 수용, 스텝별 인자 재검증)
- `app/.../relay/RelayCommand.kt`: `CommandName.BATCH("batch")`·`LIGHT_MODE("light_mode")` + `CommandParser.validate`(Worker와 같은 규칙 이중 검증)
- `app/.../relay/BatchPolicy.kt`(신규, 순수 Kotlin): 요청 파싱, `stopOnError` 기본 `true`, `timeoutMs` 기본·상한 `30_000ms` 클램프, 스텝 결과 `{ index(0부터), type, ok, durationMs, value, error }`, 전체 결과 조립(첫 실패 스텝 요약)
- `app/.../relay/WebCommandRunner.kt`: `batch` 순차 실행기 — 전체 타임아웃 타이머(30초 상한), `stopOnError`면 첫 실패에서 중단, `wait` 스텝(남은 예산으로 클램프), 스텝별 소요 시간 기록, 결과를 **한 번의 콜백**으로 반환 → `POST /result` 1회
- `app/.../relay/CommandOutcome.kt`·`ResultPayload`: `CommandOutcome.Batch` — `data`가 스텝 결과의 **단일 JSON 배열**, `ok`는 모든 실행 스텝 성공 여부, `error`는 첫 실패 요약
- Worker 결과 검증(`parseResultInput`)은 `data` 배열을 그대로 허용한다(기존 계약 변경 없음)

### B. 동적 폴링 간격(30초 유예 창 `activeUntil`)

- `app/.../state/DynamicPollPolicy.kt`(신규): 작업 실행 중·마지막 명령 완료 뒤 30초 유예 창은 **750ms**, 유휴(활성)는 **7,000ms**, 저전력 대기(`sleep`·`standby`)는 **30,000ms**, 하한 500ms. `activeUntil(completedAt)=completedAt+30_000`, `intervalMillis(now, activeUntil, executing, standby)`
- `relay/RelayPoller.kt`: `RelayPollSettings(relayUrl, token, mode)`로 변경. 명령 완료 시 `activeUntil`을 지금+30초로 연장하고 다음 간격을 동적 계산(결과 전송 직후 750ms, 대기 모드면 30초). 시작 직후에도 30초 유예 창을 연다. `executing`·`standby`·`activeUntil`는 volatile로 노출
- `service/RemoteService.kt`: `state` 응답에 현재 `pollIntervalMillis`(동적)·`activeUntil`(epoch ms)·`lightMode` 추가(`RemotePowerPlan.statusData` 선택 인자 — 기존 호출부 키 집합 유지)
- `state/RemoteMode.kt`·`StatusText.kt`·`strings.xml`: 표기를 `활성(0.75~7초 폴링)`·`활성(0.75~7초)`로 정리(대기 30초는 그대로)
- 실패 시 지수 백오프(3→6→12…60초)는 그대로 유지

### C. 경량 모드(`blockNetworkImage`) + 화면 유지

- `state/LightModePolicy.kt`(신규): 페이지 프로브 스크립트(캡차 요소·로딩 실패 이미지 참고값), 이미지/캡차 selector·실패 사유 판단, 프로브 파싱
- `web/RemoteWebContainer.kt`: `applyLightMode(enabled)`(settings `blockNetworkImage`, `RemoteSettings` 저장, `RemoteSnapshot.lightMode` 갱신), `fallbackFromLightMode(reason)`(설정 OFF로 되돌리고 상태 문구 기록), `isLightModeEffective`
  - 페이지 로드 뒤 경량 모드면 프로브 실행 → 캡차 요소 감지 시 자동 해제 + 페이지 1회 다시 읽기(재로딩 후 완료 이벤트를 보내 `open`·batch `open` 스텝이 재시도된 페이지를 기다림)
  - `click`·`type`·`scroll`(단일·batch 스텝 모두) 실패가 이미지/캡차 때문으로 보이면 자동 해제 + 페이지 재로딩 뒤 그 스텝을 **1회만** 재시도(`failOrRetryLight`)
- `web/RemoteSettings.kt`·`MainActivity`·`activity_main.xml`: 설정 체크박스 `경량 모드(이미지 로딩 차단)`(기본 OFF), `light_mode` 명령·자동 해제와 체크박스 동기화
- 화면 유지 보강: `applyScreenAwake`가 창 `FLAG_KEEP_SCREEN_ON`과 함께 WebView `keepScreenOn`을 설정하고, `onStop`·`onDestroy`(`releaseScreenAwake`)에서 플래그를 지우고 `screenBrightness`를 `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 정확히 원복. 최저 밝기 0.01f 유지

### D. Worker KV `put/list` 최적화

- `worker/src/store.ts`
  - `KV.list`: 0회(이미 단일 키 `queue` get 구조 — 유지). `writeQueueIfChanged`: 직전 원문과 FNV-1a 해시가 같으면 `put` 생략
  - 결과 읽기 캐시: KV 네임스페이스별 메모리 캐시(WeakMap, 최대 128건) → Cache API(`caches.default`, `Cache-Control: max-age=300`) → KV 순. `RESULT_CACHE_TTL_SECONDS=300`(2분 이상)
  - `saveResult`: 같은 내용 재전송은 해시 비교로 KV `put` 0회. 결과가 바뀐 경우만 put
  - 하트비트·상태 저장 경로 없음(`/health`는 무저장). Worker `package.json` 0.3.0
- 예상 일일 연산 수(무료 한도 읽기 100,000·쓰기 1,000·삭제 1,000·list 1,000): 유휴 7초 폴링 12,343 get/일(고정 3초 28,800의 약 43%), 하루 100명령 ≈ 16,000 get/일(16%). 하루 100 batch(큐가 매번 빔) ≈ enqueue put 100 + 결과 put 100 + pop delete 100 → put 200/일(20%), delete 100/일. `batch`로 4스텝을 묶으면 명령·결과 쓰기 약 1/4. 아래 README·`worker/README.md`에 동일 내용 기재

### E. 버전·문서

- `app/build.gradle.kts`: `versionCode = 7`, `versionName = "0.6.0"`; `worker/package.json` `0.3.0`
- `README.md`(v0.6.0 기능·명령 표 `batch`/`light_mode`·동적 폴링·KV 연산 수), `worker/README.md`, `AI/TASKS.md` ⑨ 마일스톤·진행 기록, 이 파일

### F. 검수 보완 (까비 — PR #10 병합 `2142aa5` 뒤 후속 커밋)

- `worker/src/store.ts` `resultContentHash`: 결과 중복 판정 해시에서 서버가 요청마다 새로 찍는 `at`을 제외 — 종전에는 같은 내용을 다시 보내도 `at`이 달라 해시가 달라져 `saveResult`의 KV `put` 스킵이 실전에서 거의 걸리지 않았고 테스트도 간헐 실패했다. 회귀 테스트 1건 추가(`at`만 다른 같은 내용 → put 0회, 내용 변경 → put).
- `worker/src/store.ts` `writeQueueIfChanged`: 32비트 FNV-1a 해시 대신 원문 문자열 정확 비교(해시 충돌 시 바뀐 큐를 쓰지 않아 같은 명령이 재배달될 수 있던 이론적 경로 제거).
- `app/.../relay/WebCommandRunner.kt` `batch`: `wait` 스텝 `ms:0`이 Worker 계약(0~30,000)과 달리 "전체 시간 초과" 실패로 처리되던 경계 버그 수정(0이면 바로 성공).

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew --no-daemon testDebugUnitTest lintDebug assembleDebug` | **BUILD SUCCESSFUL** |
| 앱 단위 테스트 | 통과 — **367개**, 실패 0 (신규 `BatchPolicyTest`·`BatchCommandParsingTest`·`LightModePolicyTest`·`DynamicPollPolicyTest`, 보강 `ResultPayloadTest`·`RemotePowerPlanTest` 등) |
| `lintDebug` | 통과 — 오류 0 (경고 8: 기존 스타일 경고) |
| `assembleDebug` | 성공 — `app-debug.apk` **35,210,865 bytes**(0.5.0 35,177,601B 대비 +33,264B), `versionCode 7` / `versionName 0.6.0`, SHA-256 `28a31fe823c757e4d27a4b49f034a11b256af7524c9253f9fdc7586ea0033ac9` |
| APK 권한(`aapt2 dump permissions`) | 기존 7종 그대로(`INTERNET`·`ACCESS_NETWORK_STATE`·`FOREGROUND_SERVICE`·`FOREGROUND_SERVICE_DATA_SYNC`·`FOREGROUND_SERVICE_MEDIA_PLAYBACK`·`POST_NOTIFICATIONS`·`WAKE_LOCK`) + androidx 자동 `DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION`. 추가 0종, 위험 권한 0건 |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit`(src·test) |
| Worker `npm test` (Node 22.24) | 통과 — **59개** (기존 48 + 신규 11: batch/light_mode 6 · KV 최적화 5) |
| 보안·누수 규칙 | 위험 권한 0·`allowBackup=false` 유지·토큰 하드코딩 0·`WebView.destroy()` 경로 유지. untracked `hs_err_pid41.log`/`replay_pid41.log`·`.github/`는 커밋하지 않음 |

### 남은 점검 (병합 후 / 실기기 까비 검수)

- 이 환경에는 실기기·에뮬레이터가 없어 `WebView` 실제 동작(경량 모드 이미지 차단·캡차 자동 해제 재시도, batch 실행 시간, KEEP_SCREEN_ON·밝기 -1f 원복)은 빌드·단위 테스트·정적 검사로만 확인했다
- 실기기: `batch`(open→wait→click→eval 등) 결과 JSON 배열 1회 왕복, 명령 완료 후 0.75초 유예 창과 30초 뒤 유휴 7초 전환, `sleep`/`wake` 30초↔동적 복귀, 캡차 페이지 자동 해제·재시도, 화면 켜 둠·최저 밝기·원복
- Worker 재배포 후 실서버에서 `batch`·`light_mode` 왕복과 KV 사용량 확인(까비·주민균 님 측)
- PR 단계 규칙대로 APK는 사람에게 전달하지 않는다


## 2026-12-18 · 원격 토렌트 2단계 PR B (엔진·서비스 통합, `0.5.0` / `versionCode 6`) · `feat/torrent-engine-pr-b`

**범위**: `AI/DESIGN-torrent.md`(2026-12-18 까비 검수 확정 §14)의 **PR B**다. `main` `841ff76`에서 분기했고,
`libtorrent4j 2.1.0-38`으로 실제 다운로드·일시정지·재개·제거를 붙이고 `TorrentManager`·`TorrentStore`·
토렌트 WakeLock·`RemoteService` 통합·상세 줄/알림/설정 체크박스·문서를 완성했다. 권한 추가 0종(7종 유지).

### A. 네이티브 의존성·빌드·버전

- `app/build.gradle.kts`: `versionCode = 6` · `versionName = "0.5.0"`, `ndk.abiFilters = arm64-v8a, armeabi-v7a`(단일 APK), `packaging.jniLibs.useLegacyPackaging = false`, 의존성 `org.libtorrent4j:libtorrent4j:2.1.0-38` + `-android-arm64` + `-android-arm`(MIT/BSD)
- `app/proguard-rules.pro`: `-keep class org.libtorrent4j.swig.libtorrent_jni { *; }` + `org.libtorrent4j.**` 유지
- **`.so` 16KB 정렬 확인**: jar를 풀어 ELF 프로그램 헤더를 직접 검사(`readelf` 없음)
  - `lib/arm64-v8a/libtorrent4j.so` 16,645,560B — `PT_LOAD align 0x4000`(16KB) ✓
  - `lib/armeabi-v7a/libtorrent4j.so` 13,858,964B — `PT_LOAD align 0x1000`(4KB, 32비트 ABI·32비트 커널용)
  - → arm64 16KB 요구 충족, FrostWire `jlibtorrent`로 바꿀 필요 없었음
- **APK 패키징**: 두 `.so` 모두 APK에 **무압축(STORED)·16KB 데이터 오프셋 정렬**(`0x3f0000`, `0x13d0000`, `mod 16384 = 0`). 다른 ABI 없음.

### B. `torrent/LibtorrentEngine.kt` (신규 — `TorrentEngine` 구현)

- 전용 `HandlerThread("torrent-engine")` 하나에서 libtorrent 호출을 순차 실행, 콜백은 이 스레드에서 한 번
- `SessionManager` 설정(`TorrentSessionPolicy.DEFAULT`): 업로드(시딩) 상한 **16 KiB/s** · `enable_upnp=false` · `enable_natpmp=false` · `enable_lsd=false` · DHT 켠다 · 리슨 `0.0.0.0:0`(임시 포트) · `active_downloads=3`. 받은 파일을 열거나 실행하지 않는다(`opensDownloadedFiles=false`). 완료(`finished`/`seeding`)되면 즉시 `pause()` + 리줌 저장(자동 시딩 안 함)
- 마그넷은 `AddTorrentParams.parseMagnetUri` → `info_hashes.get_best()` 앞 12hex를 작업 id로, 저장 폴더는 항상 `rootDir/<id>`만 쓴다(사용자 경로 없음). HTTPS `.torrent`는 직접 받아(https만·리다이렉트 최대 3회·본문 2MiB 상한·연결/읽기 8초) 
  `TorrentInfo`로 파싱 후 `TorrentPolicy.validateMetadataPaths`(경로 탈출 차단)·작업당 4GiB 검사, 바이트는 디스크에 남기지 않는다
- 알림 리스너(`AlertListener`): `ADD_TORRENT`·`METADATA_RECEIVED`·`METADATA_FAILED`·`TORRENT_FINISHED`·`TORRENT_ERROR`·`FILE_ERROR`·`SAVE_RESUME_DATA` 타입만 등록(`SessionManager`가 특수 처리하는 메타데이터·리줌 알림은 타입 지정 필수). `SAVE_RESUME_DATA`에서 `AddTorrentParams.writeResumeDataBuf`를 `sessionDir/<id>.fastresume`로 저장
- 오류 문구는 `TorrentPolicy.sanitizeError`로 마스킹 — 로그·결과에 URI·트래커·피어 IP 없음. `UnsatisfiedLinkError`면 토렌트 명령만 “이 기기의 ABI에서 토렌트 엔진을 불러올 수 없습니다”로 실패
- 재개: 핸들이 없으면(서비스 재시작) 내부 `fastresume`을 `libtorrent.read_resume_data_ex`로 읽어 `async_add_torrent` 후 `ADD_TORRENT` 알림에서 `handle.resume()`·콜백 1회(10초 안전 타임아웃). fastresume이 없으면 “다시 받을 정보가 없습니다 — torrent_add로 다시 추가해 주세요”
- **`stop()`(중점 검수)**: idempotent, 엔진 스레드에 정지 요청 → 진행 중 핸들 `pause()`+`saveResumeData()` → 600ms 플러시 대기 → **`removeListener` → `SessionManager.stop()`** → `handles/metas` 비움 → `handler.removeCallbacksAndMessages(null)` → `quitSafely()` → `join(2초)` → 남으면 `interrupt()` → `handler/thread/sessionManager/listener = null`. 정지 뒤 공개 메서드는 콜백을 부르지 않는다

### C. `torrent/TorrentManager.kt`·`TorrentStore.kt`·정책(신규, 순수 Kotlin)

- `TorrentManager`(`TorrentControl` 구현, `RemoteService` 소유): `TorrentScheduler`·`TorrentEnvironment` 인터페이스로 Android를 분리해 JVM 테스트 가능. Activity·Context 저장 없음
  - `start()`: `tasks.json` 복원 — 진행 중(`metadata`·`downloading`·`queued`)만 `interrupted`로, 완료·사용자 일시정지·오류는 유지. **엔진은 첫 `torrent_add`·`torrent_resume` 때 지연 시작**(재시작 직후 자동 네트워크 없음)
  - `add`: 소스 재검증 → 마그넷 중복 즉시 `duplicate:true` → `evaluateAdd`(Wi‑Fi·전체 10개·동시 활성 3개·여유 1GB) → 엔진 add → `TorrentPolicy.newRecord` 저장·`tasks.json` 원자적 기록 → 요약/락 콜백
  - `status`: 엔진 스냅샷 반영 후 `TorrentSnapshot.toStatusMap()`(tasks[].name은 정제된 표시 이름, 마그넷 원본·트래커·passkey 없음, `storage` 포함). `id`가 있으면 `tasks[]`를 그 작업만 추림
  - `pause`: 활성 작업은 엔진 `pause()`, 이미 멈춘·복구된 작업은 엔진 호출 없이 `paused`·`pausedByUser=true`. `resume`: Wi‑Fi·여유 공간·활성 수 재확인 후 엔진 `resume()`, 이전 라이브 상태(`metadata`/`downloading`) 유지
  - `remove(deleteFiles)`: 엔진 제거(+`deleteFiles:true`면 canonical 검증 폴더 삭제), 엔진 미시작(재시작 복구 작업)이면 매니저가 `TorrentStore.deleteTaskFiles`로 삭제. `deletedFiles` 반환
  - 1초 ticker(테스트 가능한 `TorrentScheduler`): 엔진 스냅샷 갱신·**완료 상태 반영→락 해제 콜백**·**메타데이터 크기 총 8GiB/여유 1.10배 검사→초과 시 엔진 pause+`error`**·**Wi‑Fi 끊김 자동 일시정지(`Wi‑Fi 끊김으로 일시정지`)→복귀 시 자동 일시정지분만 자동 재개(사용자 pause는 유지)**·**여유 1GiB 미만 자동 일시정지(`저장소 여유 공간 부족`, 자동 재개 안 함)**
  - `pauseAllForTimeout()`: 활성 작업 pause+`paused` 기록·저장·락 콜백
  - **`stop()`(중점 검수)**: `stopped` CAS 1회 → ticker `removeCallbacks` → 진행 중 기록 `interrupted` 저장 → 활성이었으면 `onActiveChanged(false)`(락 해제) → **`engine.stop()` 정확히 1회** → 최종 저장·참조 비움. 엔진 콜백은 모두 `scheduler`를 거쳐 `stopped` 검사 후에만 응답 → 늦은 콜백·타이머 0
- `TorrentStore`: `filesDir/torrents/tasks.json`(같은 폴더 `.tmp`에 쓰고 `fd.sync()`→`ATOMIC_MOVE` rename, 실패 시 REPLACE_EXISTING), `session/<id>.fastresume`, `getExternalFilesDir(DIRECTORY_DOWNLOADS)/torrents/<id>/`(외부 저장소 null이면 `filesDir/torrents/`·`storage:"internal"`), 리줌·폴더 삭제 헬퍼
- `TorrentPolicy` 추가: `taskIdForMagnet`(v1 `btih` 우선·v2 `btmh:1220` 접두 제외 → 앞 12hex, libtorrent `get_best()`와 일치), `taskIdFromHashHex`, `recoveredState`, `ERROR_WIFI_LOST`·`ERROR_LOW_SPACE`, `deleteTaskDir`(canonical 검증 + 심볼릭 링크 미추적, API 26 호환 `java.io.File`만 사용)
- `TorrentWakeLockPlan`: 활성(`metadata`·`downloading`)일 때만 유지, 0이면 `RELEASE`, tick 재획득 판단, `sleep`은 토렌트를 멈추지 않음
- `TorrentSessionPolicy`: 세션 설정 기본값을 순수 데이터로 고정(테스트로 확인)
- `TorrentEngine.TorrentSnapshot`에 `storage`(기본 `external`) 키 추가

### D. `RemoteService`·UI 통합

- `RemoteService.onCreate`: `TorrentManager` 생성·`start()`(저장 경로는 `filesDir/torrents` + 외부 `Download/torrents`, `storage` 라벨). `WebCommandRunner(applicationContext, deviceControl, torrentControl = torrentManager)`
- **토렌트 전용 WakeLock**: 태그 `kkabiRemoteWeb:torrent`, `PARTIAL_WAKE_LOCK`, `acquire(10분)` 타임아웃. `onActiveChanged(true)`에서 획득, 1초 tick에서 `TorrentWakeLockPlan.action(activeCount, held)`로 재획득/해제, 완료·일시정지·제거 시 `onActiveChanged(false)`로 **즉시 해제**, `cleanup()`·`onDestroy()`에서 `releaseTorrentWakeLock()`·참조 null. 기존 `kkabiRemoteWeb:playback` 락·WifiLock은 그대로
- `DeviceControl.status()` → `RemotePowerPlan.statusData(..., torrent = torrentManager?.summary())` → `state` 응답 `torrent` 6키 요약. `cleanup()`은 `torrentManager.stop()` → `releaseTorrentWakeLock()` → 기존 정리 순서, 상태에 `torrentSummary=null`
- `onTimeout(startId, fgsType)`(Android 15 dataSync 6시간): `pauseAllForTimeout()` 후 정리·`stopSelf` — 안전 일시정지·리줌 저장
- Wi‑Fi 판정: `ConnectivityManager.getNetworkCapabilities(activeNetwork)`의 `NET_CAPABILITY_NOT_METERED`+`INTERNET`(기존 `ACCESS_NETWORK_STATE`만, 위치 권한 없음). 여유 공간은 `StatFs(downloadRoot).availableBytes`
- UI: 상세 줄 맨 아래 `torrentLine`(`토렌트: 없음` / `토렌트: 1개 받는 중 · 42% · 1.2 MB/s`), 설정 패널 `Wi‑Fi에서만 토렌트 받기` 체크박스(기본 ON, `web/TorrentSettingsStore`에 저장). 알림은 기존 `StatusText.notificationBody`의 활성 시 한 줄 그대로(파일 이름·URI 없음). 추가 버튼 없음

### E. 문서

- `README.md`: `torrent_status` 설명을 실제 응답에 맞게 **정정** — `tasks[].name`은 **정제된 표시 이름을 포함**하고 원본 마그넷·트래커·passkey는 없다. v0.5.0 기능·명령 5종 표(PR A 표기 제거)·`state`의 `torrent` 요약·슬립 중 다운로드 계속·보안 원칙·기술 스택(libtorrent4j MIT/BSD)
- `AI/TASKS.md`: ⑦ PR B 완료 표시, ⑧ PR B 마일스톤 추가, 진행 기록 행
- 이 파일

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew --no-daemon -Dorg.gradle.jvmargs="-Xmx1536m" testDebugUnitTest lintDebug assembleDebug` | **BUILD SUCCESSFUL** |
| 앱 단위 테스트 | 통과 — **330개**, 실패 0 (기존 286 + 신규 44: `TorrentManagerTest` 25 · `TorrentWakeLockPlanTest` 5 · `TorrentStoreTest` 6 · `TorrentSessionPolicyTest` 4 · `TorrentRecoveryPolicyTest` 4) |
| `lintDebug` | 통과 — 오류 0 (경고 8: GradleDependency 3 · DiscouragedApi 1 · ChromeOsAbiSupport 1(의도한 arm 전용) · SetJavaScriptEnabled 1 · DataExtractionRules 1 · ObsoleteSdkInt 1) |
| `assembleDebug` | 성공 — `app-debug.apk` **35,177,601 bytes**(약 33.5MB, 0.4.1 4,277,563B 대비 +약 30.9MB), `versionCode 6` / `versionName 0.5.0`, SHA-256 `1237b1928c75fa08bd7cceca96a80d8ff39da2fa7974b2537deaa9489d480fce` |
| APK `.so` | `lib/arm64-v8a/libtorrent4j.so` 16,645,560B · `lib/armeabi-v7a/libtorrent4j.so` 13,858,964B — 둘 다 무압축(STORED), 데이터 오프셋 16KB 정렬(`0x3f0000`, `0x13d0000`) |
| `.so` ELF `PT_LOAD` 정렬 | arm64-v8a **0x4000(16KB)** ✓ · armeabi-v7a 0x1000(4KB — 32비트 ABI) → 16KB 문제 없음(FrostWire 전환 불필요) |
| APK 권한(`aapt2 dump permissions`) | 기존 7종 그대로(`INTERNET`·`ACCESS_NETWORK_STATE`·`FOREGROUND_SERVICE`·`FOREGROUND_SERVICE_DATA_SYNC`·`FOREGROUND_SERVICE_MEDIA_PLAYBACK`·`POST_NOTIFICATIONS`·`WAKE_LOCK`) + androidx 자동 `DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION`. 추가 0종, 저장소·위험 권한 0건 |
| Worker `npm test` (Node 22.24) | 통과 — **48개** (Worker 코드 변경 없음) |
| 중점 검수 — `TorrentManager.stop()` | 테스트로 확인: 엔진 `stop()` 정확히 1회, 남은 타이머 0, 늦은 스냅샷 콜백 0, 활성 `onActiveChanged` true→false, 진행 중 기록 `interrupted` 저장, 두 번째 `stop()`·`stop()` 뒤 명령은 콜백 0. 코드 확인: `LibtorrentEngine.stop()`이 `removeListener`→`SessionManager.stop()`→`quitSafely()`→`join(2초)`→`interrupt`→참조 null, 서비스 `cleanup()`·`onDestroy()`에서 `releaseTorrentWakeLock()` |
| 토렌트 민감 정보 | `tasks.json`·리줌 파일 밖의 결과·`state`·알림·로그에 원본 마그넷·트래커·passkey 없음(기존 `TorrentPrivacyTest` + `TorrentManagerTest` 2건). `tasks[].name`은 정제된 표시 이름 |

### 남은 점검 (병합 후 / 실기기 까비 검수)

- 공기계 ABI(`ro.product.cpu.abi`) 기록, 새 APK 덮어쓰기 설치
- `torrent_add`(공식 리눅스 ISO 마그넷) → `metadata`→`downloading`, `sleep` 뒤 10분 이상 진행률 증가·`dumpsys power`에 `kkabiRemoteWeb:torrent` 유지, 완료 시 자동 시딩 정지·락 해제·`completed`
- `torrent_pause`/`torrent_resume`/Wi‑Fi 끊김 자동 일시정지·복귀 재개/`torrent_remove(deleteFiles false·true)`
- 서비스 알림 `중지`·`onTimeout` 뒤 안전 일시정지·재시작 후 `interrupted` 복구·`torrent_resume` 이어 받기
- 10회 add/remove 뒤 `dumpsys meminfo` Java·Native Pss 추세 없음, 모바일 데이터 `torrent_add` 거부, 알림·`state`·결과에 이름·마그넷·패스키 미노출
- 이 환경에는 실기기·에뮬레이터가 없어 네이티브 실행(실제 다운로드)은 빌드·단위 테스트·정적 검사로만 확인했다. PR 단계 규칙대로 APK는 사람에게 전달하지 않는다
- untracked `.github/workflows/ci.yml`은 이 PR에서 스테이징하지 않았다(CI 금지 권한 패턴 확장·`.so` 목록 기록은 별도 반영 필요)

## 2026-12-18 · 원격 토렌트 1단계 PR A (프로토콜·정책·인터페이스, 버전 `0.4.1` 유지) · `feat/torrent-protocol-pr-a`

**범위**: 원격 토렌트 다운로드 기능 통합 설계 `AI/DESIGN-torrent.md`(2026-12-18 까비 검수 통과, §14 결정 6가지 확정)의 **PR A**다.
`main` `ed0be16`에서 분기했고, **네이티브 `libtorrent4j` 의존성과 `TorrentManager` 구현은 넣지 않는다**(PR B `v0.5.0` / `versionCode 6` 범위).
따라서 APK에 `.so` 0개, 권한 7종 그대로, 버전 `0.4.1`/`versionCode 5` 유지.

### A. Worker — 명령 16종·큐 상한 32건

- `worker/src/commands.ts`: `ALLOWED_COMMANDS`에 `torrent_add`·`torrent_status`·`torrent_pause`·`torrent_resume`·`torrent_remove` 추가(16종), `TORRENT_COMMANDS`·상수(`MAX_MAGNET_URI_LENGTH` 4096·`MAX_TORRENT_URL_LENGTH` 2048·`MAX_TORRENT_NAME_LENGTH` 120·`TORRENT_ID_PATTERN`). `validateTorrentUri` — 마그넷 `/^magnet:\?/i`·길이·공백/제어문자 불가·`xt=urn:btih:`(40 hex 또는 32 base32) 또는 `xt=urn:btmh:1220`(64 hex) 필수 / HTTPS `.torrent` URL(https만·URL 파싱·userinfo 불가·호스트 필수·경로 `.torrent` 끝). `name`은 제어문자 제거·trim 뒤 1~120자, `id`는 `^[a-f0-9]{12}$`, `deleteFiles`는 불리언만
- `worker/src/store.ts`: `MAX_QUEUE_LENGTH = 32`, `enqueueCommand`이 `EnqueueResult`를 돌려주고 만료분 제외 32건 이상이면 `queue_full` — `index.ts`가 `429 명령 큐가 가득 찼습니다`로 응답
- `worker/test/worker.test.ts`: 기존 34개 중 "명령 200건 폴링" 테스트는 POST 큐 상한 도입에 맞춰 KV에 200건을 직접 시드하는 방식으로 바꾸고 폴링 동작(get 1회/put 199/delete 1)은 그대로 검증. 신규 14개(명령 16종·토렌트 5종 큐 저장·마그넷 v1 hex/base32/v2·잘못된 마그넷·HTTPS `.torrent` URL 허용/거부·name 경계·id 검증·deleteFiles 타입·큐 상한 429·만료분 제자리 제외·결과 저장·왕복) — **48개 통과**

### B. Android 앱 — 파싱·정책·인터페이스(네이티브 의존 없음)

- `relay/RelayCommand.kt`: `CommandName` 5종·`isTorrentCommand`·이름표, `RelayCommand` 접근자(`torrentUri`·`torrentName`·`torrentId`·`torrentDeleteFiles` 기본 false), `CommandParser.validate` 토렌트 규칙(Worker와 동일)
- `relay/TorrentControl.kt`(신규 인터페이스, 콜백 1회 규칙) + `relay/WebCommandRunner.kt`: `torrentControl` 생성자 인자(기본 null), 토렌트 5종 디스패치·15초 타임아웃·제어 창구가 없으면 "토렌트 엔진이 준비되지 않았습니다" 실패
- `torrent/TorrentLimits.kt`(신규): 확정 정책값 — 시딩 기본 끔·업로드 16KiB/s, Wi‑Fi 전용 기본 ON, 동시 활성 3개·전체 10개·총 8GiB·작업당 4GiB·최소 여유 1GiB·여유 배수 1.10, `.torrent` 파일 2MiB, 리다이렉트 3회, WakeLock 10분, 명령 15초
- `torrent/TorrentEngine.kt`(신규): 순수 인터페이스와 데이터 클래스 — `TorrentState`(metadata/downloading/paused/completed/error/interrupted/queued, `isActive`는 metadata·downloading만), `TorrentSource`, `TorrentTask.toSafeMap()`, `TorrentSummary.toStateMap()`(6키), `TorrentSnapshot.toStatusMap()/toSummary()`, `TorrentAddResult.toSafeMap()`, `TorrentRecord.toSafeMap()`(tasks.json 허용 6필드), `TorrentResult`/`TorrentFailure`
- `torrent/TorrentPolicy.kt`(신규): `checkSource`(마그넷 v1/v2·HTTPS `.torrent` URL), `magnetInfoHash`(base32 → hex 디코드 포함 중복 판정 키), `isValidId`, `isValidDisplayName`/`sanitizeDisplayName`, `isSafeTorrentPath`/`validateMetadataPaths`(`..`·절대경로·역슬래시·NUL/제어문자·`:`·Windows 예약어·빈 조각 차단), `isInsideRoot`/`taskDir`(canonical + 심볼릭 링크 거부), `evaluateAdd`/`evaluateSize`/`isLowSpace`/`networkRejection`/`shouldAutoPauseOnWifiLoss`, `summaryLine`/`notificationLine`/`formatRate`/`formatBytes`/`percentOf`/`roundProgress`, `redactUri`/`maskSensitive`/`sanitizeError`/`logLine`, `encodeRecords`/`decodeRecords`/`newRecord`, `sanitizeSummaryMap`
- **민감 정보 미노출(중점 검수)**: 원본 마그넷·트래커 passkey는 엔진 입력(`TorrentSource`)에만 쓰고, `tasks.json`(`TorrentRecord` 허용 필드만·이름 정제·오류 마스킹), 로그(`logLine`은 링크·마그넷 통째로 제거), 알림(활성 시 숫자 요약 한 줄만), 결과 JSON(`TorrentTask`/`TorrentSummary`/`TorrentAddResult` 안전 맵) 어디에도 남기지 않는다 — `TorrentPrivacyTest` 8건으로 검증
- `state/RemoteWebState.kt`: `RemoteSnapshot.torrentSummary` 추가. `state/RemotePowerPlan.kt`: `statusData(..., torrent: TorrentSummary? = null)` — 전달 시에만 `torrent` 키 추가. `relay/DeviceControl.kt`: `idleStatus(torrent = null)`. `relay/StateProbe.kt`: `merge(..., torrent)`가 `torrent` 6키 요약을 항상 넣고(없으면 0 요약), 섞인 이름·URI 키를 걸러낸다. `state/StatusText.kt`: `torrentLine`, 알림 본문에 활성 토렌트가 있을 때만 `토렌트 1개 · 42% · 1.2 MB/s` 한 줄 추가(파일 이름·URI 없음)
- 테스트 신규 59개: `TorrentPolicyTest` 23 · `TorrentCapacityTest` 8 · `TorrentCommandParserTest` 10 · `StateProbeTorrentTest` 4 · `StatusTextTorrentTest` 6 · `TorrentPrivacyTest` 8 (+ 테스트 대역 `FakeTorrentControl`)
- 문서: `AI/DESIGN-torrent.md`(확정 §14 반영), `README.md`, `worker/README.md`, `AI/TASKS.md` ⑦ 마일스톤, 이 파일

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` | 통과 — **286개**, 실패 0 (기존 227 + 신규 59) |
| `./gradlew lintDebug` | 통과 — 오류 0 |
| `./gradlew assembleDebug` | 성공 — `app-debug.apk` 4,354,645 bytes(0.4.1 4,277,563 대비 +77KB, 코드 증가분), `versionCode 5` / `versionName 0.4.1`, SHA-256 `e92a4d79766c8f2cd583b6394e9af8abc7302da1bc16a26905ab236be0b506f5` |
| APK `.so` | 0개(네이티브 `libtorrent4j` 미추가 확인) |
| APK 권한(`aapt2 dump permissions`) | 기존 7종 그대로(`INTERNET`·`ACCESS_NETWORK_STATE`·`FOREGROUND_SERVICE`·`FOREGROUND_SERVICE_DATA_SYNC`·`FOREGROUND_SERVICE_MEDIA_PLAYBACK`·`POST_NOTIFICATIONS`·`WAKE_LOCK`) + androidx 자동 `DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION`, 위험·저장소 권한 0건 |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit`(src·test) |
| Worker `npm test` (Node 22.24) | 통과 — **48개** |

### 남은 점검 (병합 후)

- 까비 검수: 토렌트 명령 계약·마스킹(`tasks.json`·로그·알림·결과)·`TorrentManager.stop()` 누수 규칙은 PR B에서 실측
- Worker 재배포 후 PR B(`v0.5.0`)에서 `libtorrent4j 2.1.0-38` + `arm64-v8a`·`armeabi-v7a` ABI jar 연동, `TorrentManager`/`RemoteService` 전용 WakeLock·저장소·UI·CI·실측 크기·실기기 검수

## 2026-12-18 · 0.4.1 (versionCode 5) · `feat/ux-polish-v041`

**범위**: 사용자 요청 "그동안 ux도 좀 수정해"(2026-12-18 00:58) — 2026-12-17 실사용에서 드러난 화면 불편 3가지(검은 화면 오인, 상태를 한눈에 못 봄, 좁은 화면에서 설정이 웹 화면을 밀어냄)를 고친 **화면 UX PR**이다.
`main` `c8a757d`에서 분기했고, **기능·데이터·보안 규칙은 그대로** 둔 채 표시 방식만 다듬었다(상세 줄·토글·시트·명령 API 무변경, 권한 7종 그대로).

### A. 빈 화면·중계 주소 오인 방지

- **증상(실사용)**: 2026-12-17 22:04·22:10과 13:03, 공기계 웹 화면이 협회 페이지가 아니라 `about:blank`/중계 주소(`…workers.dev`)로 남아 **검은 화면**이 됐고, 사용자는 "화면이 안 떠"라고 했지만 원인(정상 대기 vs 고장)을 화면에서 알 수 없었다.
- `state/UrlDisplay.kt`(신규·순수 Kotlin): `isBlankUrl`(`""`·`about:blank`), `hostOf`, `isRelayAddress`(설정한 릴레이 호스트 또는 `*.workers.dev`), `forAddressField`(빈 화면·중계 주소면 **빈 문자열**), `forScreen`(상세 줄에서 `중계 서버 주소(웹 화면 아님)`·`아직 열린 페이지 없음`으로 바꿔 표시)
- `state/WebPlaceholder.kt`(신규·순수 Kotlin): 웹뷰 위에 겹칠 안내 카드 문구를 정한다. `STOPPED`(중지됨 — 시작 안내) / `WAITING`(원격 대기 중 — "명령이 오면 여기에 페이지가 열립니다", 릴레이 미설정이면 설정 안내) / `RELAY_ADDRESS`(릴레이 주소가 열려 있음) / `PAGE_ERROR`(로딩 실패 사유 + 새로고침 안내) / `HIDDEN`(실제 페이지가 떠 있으면 아무것도 덮지 않음). 카드 아래에 `릴레이 연결됨 · 마지막 명령 · 3분 전`을 함께 보여 준다
- `MainActivity`: `onCreate`에서 마지막 주소가 중계 주소면 저장값을 지우고 입력칸도 비운다. `‘이동’`을 누를 때 중계 주소면 열지 않고 "중계 서버 주소예요 — 웹 페이지 주소를 넣어 주세요"로 막는다(주소창에 중계 주소가 섞여 검은 화면이 되던 경로 차단). 릴레이 설정 저장 시 마지막 주소가 새 중계 주소와 같으면 함께 지운다
- `web/RemoteWebContainer`: `currentUrl()`(화면이 실제 주소로 그리기), `reloadCurrent()`(빈 화면이면 `false` — 헛새로고침 없음) 추가. 메인 프레임 로딩 실패 사유를 `RemoteSnapshot.pageError`로 남기고(성공·새 열기에서 지움), `about:blank`로 끝난 경우 앞서 기록한 사유를 유지한다
- 레이아웃: `webHost`는 `attachTo()`가 `removeAllViews()`로 비우는 자리이므로, 안내 카드는 **형제 뷰**(`webArea` 아래 `placeholderCard`)로 두어 부착·분리 때 지워지지 않게 했다

### B. 연결·폴링·전원 상태 한눈에 보기

- `state/StatusBadge.kt`(신규): `StatusBadge`(중지 / 시작 중 / 연결 대기 / 실행 중 / 절전 / 연결 오류)와 `BadgeTone`(색조) — 판단은 `StatusBadgePlan.badge(phase, relayConfigured, standby, pollPhase)` 한 곳. 멈춤 → 중지, 시작 중 → 시작 중, 릴레이 미설정 → **연결 대기**, 저전력 → **절전**(오류보다 모드 우선), 폴링 실패 → **연결 오류**, 그 밖 → 실행 중. 색은 `values/colors.xml`에만 두어 상태 로직은 Android에 기대지 않는다
- 위쪽 카드를 **배지 한 줄 + 요약 두 줄**로 재구성: `state/StatusText`에 `stateChips`(`릴레이 연결됨 · 화면 유지 · 활성(3초)`), `pollSummary`(알림용 `PollReportText.compact` 재사용), `commandSummary`(`마지막 명령 · 원격 깨우기 · 3분 전`), `relativeTime`(`방금`/`3분 전`/`2시간 전`/`1일 전`) 추가
- `RemoteSnapshot.lastCommandAtMillis` 추가 — `RemoteWebStateStore.update`가 **문구가 바뀐 순간**에만 시각을 남긴다(폴링 주기마다 도는 갱신에서 시각이 밀리지 않게). 기존 `lastCommand`·`updatedAtMillis` 의미는 그대로
- 좁은 화면 대응: 칩·요약 줄은 `maxLines=2`+`ellipsize=end`, 동작 버튼 4개(시작·중지·UA·설정)는 한 줄에 `autoSizeTextType`(9~12sp)로 넣어 겹치거나 잘리지 않게 했다

### C. 자주 쓰는 주소 · 새로고침 · 접는 설정 패널

- 주소 줄: `입력 · 이동 · ↻(새로고침)`을 한 줄에. `새로고침`은 열린 페이지를 다시 읽고, 아직 페이지가 없으면 입력칸 주소를 열며, 둘 다 없으면 안내 토스트
- `state/PanelPlan.kt` + `web/UiPanelStore.kt`(신규): 설정 패널(화면 꺼짐 방지·최저 밝기·릴레이 설정)은 **실행 중이면 기본 접힘**, 상세 줄은 **기본 펼침**. 사용자가 접거나 편 선택은 저장되어 회전·재시작 뒤에도 유지
- 기존 상세 줄(URL·제목·재생·마지막 명령·릴레이·폴링·모드)과 화면 토글·릴레이 시트·UA 전환·시작/중지는 **값·형식 그대로** ‘자세히’/‘설정’ 안에 남겼다(삭제·단순화 없음)
- 보안 규칙 유지: 알림·상태 어디에도 토큰·Authorization을 넣지 않고, `ForegroundService`는 여전히 Activity 참조를 갖지 않으며, `sleep` 시 밝기 원복(`BRIGHTNESS_OVERRIDE_NONE`)도 그대로다(변경 없음). 릴레이 *설정* 표시(상세 줄)는 비밀이 아닌 URL만 보여 준다

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew --no-build-cache testDebugUnitTest` | 통과 — **227개**, 실패 0 (0.4.0의 192 + 신규 35: `StatusBadgePlanTest` 9 · `UrlDisplayTest` 5 · `WebPlaceholderPlanTest` 9 · `StatusTextUiTest` 7 · `PanelPlanTest` 3 · `RemoteWebStateStoreTest` 2) |
| `./gradlew --no-build-cache lintDebug` | 통과 — 오류 0 (경고 7건: `GradleDependency` 3 · `DiscouragedApi` 1 · `SetJavaScriptEnabled` 1 · `DataExtractionRules` 1 · `ObsoleteSdkInt` 1 — 모두 기존 스타일 경고) |
| `./gradlew --no-build-cache assembleDebug` | 성공 — `app-debug.apk` 4,277,563 bytes, `versionCode 5` / `versionName 0.4.1`, SHA-256 `a2d5a495f7c86705eba1f1906cf712dda3cad3bf4d3fa326d4e7e327f2ea7ae3` |
| 권한·위험 권한 | 변경 없음(7종, 위험 권한 0건) — 매니페스트를 건드리지 않았다 |
| 토큰 노출 | 새 문구·카드·배지·상세 줄 어디에도 토큰이 없다(테스트로 확인). 알림 본문 규칙도 그대로 |

### 남은 점검 (병합 전)

- 실기기(까비 검수): 좁은 공기계 화면에서 배지·요약 두 줄이 잘리지 않는지 / `about:blank`·중계 주소에서 안내 카드가 뜨고 실제 페이지에서는 사라지는지 / `자세히`·`설정` 접기가 회전·재시작 뒤에도 유지되는지 / `새로고침`이 재생 중 페이지에 영향이 없는지
- 레이아웃 실물 확인은 이 환경에 에뮬레이터가 없어 빌드·린트·단위 테스트로만 검증했다(아래 화면 구성은 실기기 검수에서 확인 필요)
- APK는 PR 단계 규칙(AI/TASKS.md 운영 규칙 1)대로 만들지 않았고, 위 `assembleDebug`는 **빌드 성공 확인용**이다

## 2026-12-17 · 0.4.0 (versionCode 4) · `feat/v0.4.0-server-background-mode`

**범위**: v0.4.0 (PR #6) — ① 백그라운드 실행 유지 ② 서버처럼 외부에서 켜고 끄기 ③ 웹 자동화 보강 ④ 버전·문서.
`main` `4c7fef7`에서 분기했고, 까비 검수 필수 4항목(권한·알림 보안 / RAM·수명주기 / `sleep`·`wake`·폴링 / `type`·쿠키·Worker 호환)을 반영했습니다.

### A. 백그라운드 실행 유지 (①)

- `web/RemoteWebContainer`: 화면이 사라지면 `park()`로 WebView를 **서비스가 소유한 오프스크린 호스트**(`applicationContext`으로 만든 `FrameLayout`)에 옮긴다. 파기하지 않고 `onResume()`·`resumeTimers()`만 불러 JS 타이머·네트워크·재생을 이어 간다. `onPause()`·`pauseTimers()`는 코드 어디에서도 부르지 않는다.
- `MainActivity.onStop`/`onDestroy`: `detach()` 대신 `park()` — 서비스가 재생 중이든 아니든 Activity 생명주기가 WebView를 파기하지 않는다.
- `RemoteWebContainer.attachTo()`가 **WebView를 새로 만들지 않는다**(서비스만 `obtain()`으로 생성). 서비스가 멈춘 뒤 화면이 빈 WebView를 새로 만들어 남기는 경로를 없앴다.
- `RemoteService.onDestroy`: `handler.removeCallbacksAndMessages(null)` → 폴러 정지 → 리스너 해제 → **무조건 `cleanup()`**(WebView `destroy()`·WakeLock `release()`·알림 정리). `lifecycle` 판단과 무관하게 한 번 더 정리하는데, 각 정리 함수는 여러 번 불러도 안전하다.
- `PARTIAL_WAKE_LOCK`은 `acquire(10분)` 타임아웃으로 잡고, 1초 tick에서 놓쳤으면 다시 잡는다. `cleanup`에서 반드시 `release()`.

### B. 외부에서 켜고 끄기 (②)

- `worker/src/commands.ts`: 허용 명령을 5종 → **11종**으로 확장(`type`·`scroll`·`sleep`·`wake`·`standby`·`resume`). `WEB_COMMANDS`/`POWER_COMMANDS` 상수로 구분.
- `state/RemoteMode.kt`: `ACTIVE`(3초 폴링) / `STANDBY`(30초 폴링) + `standby`·`intervalLabel`. `RemoteModeStore`(SharedPreferences)에 저장해 재시작 뒤에도 유지.
- `relay/RelayPoller`: `RelayPollSettings.intervalMillis`를 매 주기 읽어 모드 전환을 반영하고, `poke()`로 `sleep`/`wake`/`standby`/`resume` 직후 바로 한 번 확인한다(폴러 재생성 없음). `STANDBY_INTERVAL_MILLIS = 30_000`·`MIN_INTERVAL_MILLIS = 1_000`.
- `RemoteService`의 `DeviceControl` 구현:
  - `sleep(standby=true)`: `ScreenAwakeStore` 꺼짐 방지 OFF + 밝기 원복(`BRIGHTNESS_OVERRIDE_NONE` = -1f, 다음 `render`에서 창에 적용) + 저전력 대기. **서비스·폴러·WebView는 그대로** — 30초 폴링으로 `wake`를 받는다.
  - `wake`: 꺼짐 방지 ON + 활성(3초) 복귀 + WakeLock 재확보.
  - `standby`/`resume`: 화면 설정은 그대로, 폴링 주기만 전환.
- `state` 응답(앱 → `POST /result` data)에 `serviceRunning`·`screenAwake`·`standby`·`activityVisible`(+`mode`, `pollIntervalMillis`) 포함(`RemotePowerPlan.statusData` + `StateProbe.merge`). `activityVisible`은 `state/ActivityVisibility`(boolean 하나, Activity 참조 없음)에서 온다.

### C. 웹 자동화 보강 (③)

- `relay/WebScripts.kt`
  - `type(selector, text, clear, submit)`: `querySelector` → `scrollIntoView`·`focus` → **native value setter**(React/Vue 인식) 또는 `contenteditable` → `input`·`change` 이벤트 → (옵션) Enter 키 이벤트 + `form.requestSubmit()`/`form.submit()`. `input`·`textarea`·`contenteditable`만 허용하고 그 밖은 실패로 돌려준다. 결과는 `{tag,length,submitted}` — **입력값은 반환하지 않는다**.
  - `scroll(selector|x,y,behavior)`: selector면 `scrollIntoView({block:'center'})`, 좌표면 `window.scrollTo`. `behavior`는 `instant`·`smooth`·`auto`만.
  - 글자·selector는 `WebScripts.quote()`가 `JSONObject.quote`로 이스캐프하고, JVM 단위 테스트(org.json 스텁)에서는 같은 JSON 규칙의 `Json.stringify`로 대신한다. 따옴표·역슬래시·줄바꿈·제어문자 왕복 테스트 포함.
- `relay/WebCommandRunner.kt`: `type`·`scroll`·전원 4종 dispatch, `state`에 기기 상태 병합, `open`(페이지 완료)·`click`·`type` 뒤 `RemoteWebContainer.flushCookies()`.
- `web/PopupPolicy.kt` + `RemoteWebContainer.onCreateWindow`: `window.open`·`target="_blank"`을 가로채 https로 확인한 주소만 **현재 창에서** 연다(보이지 않는 sink WebView 1개 재사용, 서비스 종료 시 파기). `supportMultipleWindows=true`.
- `ScreenCapture.ensureMeasured`: 오프스크린(park)에서도 크기가 0이면 측정해 렌더링·캡처가 가능하게 함.

### D. 까비 검수 필수 4항목

1. **권한·알림 보안** — 권한은 7종 그대로(`INTERNET`·`ACCESS_NETWORK_STATE`·`FOREGROUND_SERVICE`·`FOREGROUND_SERVICE_DATA_SYNC`·`FOREGROUND_SERVICE_MEDIA_PLAYBACK`·`POST_NOTIFICATIONS`·`WAKE_LOCK`). **상주 알림 본문에서 URL을 제거**하고 재생 상태·모드·폴링 요약(시각·횟수·HTTP 코드)만 남겼다. 알림 제목·본문·상태 문구·결과 어디에도 토큰·페이지 내용이 없다(테스트로 확인).
2. **RAM·수명주기** — 서비스는 `applicationContext`만 쓰고 Activity/Window 참조를 필드로 갖지 않는다(화면 여부는 `ActivityVisibility` boolean). WakeLock은 항상 타임아웃을 걸고 `onDestroy`/`cleanup`에서 해제. `onDestroy`는 `lifecycle` 판단과 무관하게 `cleanup()`을 불러 **WebView `destroy()`를 보장**한다. `park` 호스트·popup sink도 같은 `destroy()`에서 파기.
3. **`sleep`/`wake`·폴링 제어** — `sleep`·서비스 종료 시 밝기를 `BRIGHTNESS_OVERRIDE_NONE`(-1f)로 되돌린다. `sleep`/`standby`(30초 폴링, `wake` 수신 가능)와 **완전 정지**(알림 `중지` → `destroy()`·`release()`, 폴링 없음, 다시 시작해야 함)를 코드·문서·`state`(`serviceRunning`+`standby`)에서 구분했다.
4. **`type`·스크롤·쿠키·Worker 호환** — 기존 `/cmd`·`/next`·`/result` 계약은 그대로이고 명령 이름만 추가됐다(기존 5종 동작 불변, Worker 테스트 28건 그대로 통과 + 6건 추가). `type` 글자는 `JSONObject.quote` 규칙 이스캐프, 쿠키는 `CookieManager.flush()`만 쓰고 값은 응답·로그에 남기지 않는다.

### E. 버전·문서

- `app/build.gradle.kts`: `versionCode = 4`, `versionName = "0.4.0"`
- `README.md`(백그라운드·원격 전원 제어·명령 11종·sleep/정지 구분·보안), `worker/README.md`(명령 11종), `AI/TASKS.md`(⑤ 마일스톤·진행 기록), 이 파일

### F. 까비 검수 회귀 수정 — WebView 동적 부착 (2026-12-17)

**지적**: 앱 화면을 보는 중에 서비스가 WebView를 만드는 순간(`시작`·`열기` 첫 호출) 화면 프리뷰 자리(`webHost`)에 아무 것도 붙지 않아 **빈 검정 영역**으로 남고, 반대로 모든 상태 갱신마다 붙이면 `removeView`/`addView`가 반복되어 **깜빡임·입력 포커스 손실**이 난다.

- `state/WebHostPlan.kt`(신규·순수 Kotlin): `WebHostAction`(ATTACH_SCREEN·PARK_OFFSCREEN·LEAVE)과 두 판단을 한 곳에 모았다.
  - `onRender(running, alive, screenActive, onScreen)` — 서비스 실행 중(STARTING·RUNNING) + WebView 생존 + 화면이 앞에 있을 때만 `ATTACH_SCREEN`, **이미 화면에 붙어 있으면 `LEAVE`**(idempotent). `screenActive == false`(뒤로 간 화면에 늦게 온 갱신)면 붙이지 않는다 — `onStop`이 park한 WebView를 되돌리면 백그라운드 유지가 깨진다.
  - `onServiceObtain(alive, onScreen, onParkHost)` — 새 WebView(부모 없음)면 `PARK_OFFSCREEN`, **화면에 붙어 있으면 `LEAVE`**(앱을 보는 중 `ACTION_START`/`ACTION_OPEN`을 다시 눌러도 화면에서 떼어 내지 않음), 이미 오프스크린 호스트에 있으면 `LEAVE`.
- `web/RemoteWebContainer`
  - `parkUnlessOnScreen()`(신규) — `obtain()` 직후 불러 **서비스 오프스크린 호스트에 우선 자리를 잡게** 한다. `park()`를 그대로 부르면 보이는 화면에서 WebView를 낚아채므로, 화면에 붙어 있을 때는 건드리지 않는다.
  - `isOnScreen()`·`isParked()`(신규) — 부모가 화면 호스트인지/오프스크린 호스트인지 boolean으로만 알려 준다(Activity·Window 참조를 넘기지 않음).
  - `attachTo()`는 기존대로 **부모가 같은 호스트면 즉시 반환**하고 `park()`도 이미 오프스크린 호스트에 있으면 아무 것도 하지 않는다(둘 다 idempotent).
- `service/RemoteService.ensureWebView()` — `obtain()` → `RemoteWebContainer.parkUnlessOnScreen()` → `ScreenCapture.ensureMeasured(view)` 순서로 바꿔, 화면이 없어도 크기를 갖고(렌더링·`screenshot` 가능) 화면이 보이면 그대로 둔다.
- `ui/MainActivity.render()` — `syncWebHost(snapshot)` 추가: `WebHostPlan.onRender`가 `ATTACH_SCREEN`을 돌려줄 때만 `RemoteWebContainer.attachTo(binding.webHost)`를 부른다. 상태 갱신은 3초 폴링·명령마다 여러 번 오므로 `LEAVE`면 아무 것도 하지 않아 깜빡임·포커스 손실이 없다.
- 테스트: `state/WebHostPlanTest.kt` 8건 — ① 실행 중이면 화면에 붙임 ② 이미 붙어 있으면 다시 옮기지 않음 ③ 서비스 멈추면 빈 WebView를 붙이지 않음 ④ 뒤로 간 화면의 늦은 갱신은 붙이지 않음 ⑤ 새 WebView는 오프스크린에 먼저 부착 ⑥ 화면에 붙은 WebView는 서비스가 떼어내지 않음 ⑦ 이미 오프스크린이면 무동작 ⑧ WebView 없으면 무동작

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` | 통과 — **192개**(0.4.0 184 + 검수 회귀 수정 `WebHostPlanTest` 8), 실패 0 |
| Worker `npm test` (Node 22.24) | 통과 — **34개** (기존 28 + 신규 6: `type`/`scroll` 검증·전원 명령·sleep standby·전원 명령 왕복) |
| Worker `npm run typecheck` | 통과 — `tsc --noEmit`(src·test) |
| `./gradlew assembleDebug` | 성공 — `app-debug.apk` 4,255,363 bytes, `versionCode 4` / `versionName 0.4.0`, SHA-256 `7ad8e63fe40ff6274b2b978b47de162a0da214957e22678d40ce7c025adebab3` |
| `./gradlew lintDebug` | 성공 — 오류 0 (경고 10건은 기존 GradleDependency·ButtonStyle·SetJavaScriptEnabled 등 스타일 경고). 확인 중 `NotificationManagerCompat.notify`의 `MissingPermission` 1건을 발견해 Android 13+ `POST_NOTIFICATIONS` 검사를 인라인으로 넣고 해결 |
| APK 권한(`aapt2 dump permissions`) | 7종 + `com.kkabi.remoteweb.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION`(androidx 자동, 위험 권한 아님). 0.3.0과 동일, 추가 0건 |
| 위험 권한 | 0건 — `AccessibilityService`·`SYSTEM_ALERT_WINDOW`·`READ_SMS` 없음 |
| 토큰·URL·쿠키 노출 | 알림·화면 상태·결과에 토큰 없음, 알림에는 URL 없음. `type` 결과는 길이만, 쿠키는 flush만 (테스트 포함) |

### 남은 점검 (병합 전)

- 실기기(까비 검수): 앱을 뒤로 보내거나 화면을 꾸어도 재생·폴링 지속 / `sleep` 뒤 자동 슬립 및 `wake` 복귀 / `type`·`scroll`로 로그인·출석체크 폼 처리 / 팝업이 현재 창에서 열리는지 / 10회 open/close `dumpsys meminfo` RAM
- Worker 재배포(까비·주민균 님 측 담당): 새 명령 6종은 배포된 Worker에 반영돼야 실제로 쓸 수 있다. 기존 API 계약은 그대로라 Worker를 먼저 배포해도 0.3.0 앱이 깨지지 않는다(모르는 명령은 앱이 `Bad`로 거부).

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
