# AI/CHANGELOG — 빌드·검증 기록

형식: 날짜 · 버전 · 브랜치/커밋 · 통과 항목 · 남은 점검.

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
