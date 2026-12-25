# AI/TASKS — 역할 분담과 MVP 마일스톤

이 문서는 `kkabi-remote-web`(까비 리모트 웹)의 공동 작업 기준입니다. 작업을 시작하기 전에 이 파일과 `README.md`를 읽고, 진행 상황은 이 파일의 체크박스로 맞춥니다.

## 1. 역할 분담

확정된 분담입니다(2026-12-16 · PR #1 검수 반영). 코드 작성·수정 권한은 **까바·주민균 님 양측 전담**이고,
그 밖의 AI는 코드를 직접 쓰지 않고 기술 자료 수급과 의견 제시, 주민균 님 측 전달을 맡습니다.

| 파트 | 담당 | 범위 |
| --- | --- | --- |
| **코드 작성·수정(전담)** | 까바(`@narcion-spec`), 주민균 님(`@joomingyun7`) 및 그 양측의 피클 | `app/`(Android·WebView·Service·명령 실행), `worker/`(Cloudflare Worker), 테스트, CI |
| **검수·병합·전달** | 까비(주민균 님 측 피클) | PR 리뷰, RAM 누수·권한·토큰 처리 점검, `main` 병합, 최종 APK 검증·전달 |
| **기술 자료 수급·의견 제시** | 그 밖의 참여 AI | 코드를 직접 수정하지 않음. 공식 문서·레퍼런스 조사, 설계 의견 제안, 주민균 님 측으로 메일·자료 전달 |

### 운영 규칙

1. **PR 단계에서는 APK를 만들지 않습니다.** `main` 병합 후 최종본만 한 번 빌드해 검증하고, APK 파일은 **한 사람만** 전달합니다(한도가 넉넉한 쪽).
2. **매 빌드 전 RAM 누수 점검은 필수**입니다. 점검 없이 통과시킨 PR은 병합하지 않습니다.
3. **파일명·릴리스 이름은 까비가 정합니다.** 같은 파일을 양쪽이 동시에 수정하지 않습니다(작업 전 `git pull`).
4. **토큰·키·keystore는 커밋하지 않습니다.** Worker secret과 앱 `EncryptedSharedPreferences`에만 둡니다.
5. 위험 권한(`AccessibilityService`, `SYSTEM_ALERT_WINDOW`, `READ_SMS` 등)은 **넣지 않습니다.** 필요해 보이면 먼저 제안하고 합의합니다.
6. 화면이 통째로 바뀌는 변경(구조·설정 화면 전면 교체)의 병합은 사용자 확인을 받습니다.

### 완료 정의 (Definition of Done)

- [x] `./gradlew assembleDebug` 성공, 단위 테스트 통과 (2026-12-16: ③ 단계에서 앱 111개 + Worker 21개 / 2026-12-17: ④ 단계에서 앱 139개, ⑤ 단계에서 앱 184개 + Worker 34개)
- [x] 위험 권한 0건 (`AndroidManifest.xml` 확인 — ③ 단계에서 `FOREGROUND_SERVICE_MEDIA_PLAYBACK` 1개만 추가, 위험 권한 아님)
- [x] 토큰·키 하드코딩 0건
- [ ] RAM 누수 점검 결과 기록(전/후 `Pss Total`, 10회 open/close) — 실기기 필요
- [x] README 또는 AI 문서에 동작 변경 반영 (`AI/CHANGELOG.md`)

## 2. MVP 마일스톤

### ① Android 골격 (Gradle + WebView + WakeLock + ForegroundService)

- [x] `app/` 모듈 생성: Kotlin, minSdk 26, targetSdk 35, AGP 8.7.x, Gradle 8.9, `namespace = com.kkabi.remoteweb`
- [x] `MainActivity`: 상태 표시 화면(연결 상태, 현재 URL, 마지막 명령, 재생 시간) + 수동 URL 입력
- [x] `WebView`: JS·DOM storage·미디어 자동재생 허용, 쿠키 유지, 데스크톱/모바일 UA 전환, `setAllowFileAccess(false)`
- [x] `RemoteService`: Foreground Service(`dataSync`) + `PARTIAL_WAKE_LOCK` + `WifiLock`(옵션), 알림에 현재 URL·재생 시간 표시, 알림에서 중지
- [x] WebView는 Activity가 아니라 앱 범위 컨테이너가 소유(서비스 유지 중 화면 회전·백그라운드에서 재생이 끊기지 않게)
- [x] 권한: `INTERNET`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, `POST_NOTIFICATIONS`, `WAKE_LOCK` 만 사용(+ `ACCESS_NETWORK_STATE`)
- [x] 종료 시 정리: WebView `destroy()`, WakeLock 해제, Service `stopSelf()`
- [x] (까비 요청 2026-12-16) 릴레이 URL + Bearer 토큰 설정 시트 — 앱 내에서 입력·교체, 특정 도메인·토큰 하드코딩 없음, `https://` 검증
- [x] (까비 요청 2026-12-16) 토큰 보안 저장 — Android Keystore 기반 `EncryptedSharedPreferences`(`EncryptedSecretStore`), 미지원/테스트용 `InMemorySecretStore` 분리, 화면·알림·로그 마스킹
- [x] (까비 요청 2026-12-16) 상태 화면에 릴레이 `설정됨`/`미설정` 표시(폴링 루프는 ② 단계)

**DoD**: 공기계에 설치해 URL을 열고, 화면을 꺼도 영상이 계속 재생되며, 앱 종료 후 메모리 누수 0.
(로컬 빌드·단위 테스트 통과. 실기기 재생·누수 점검은 까비 검수 단계에서 확인)

### ② Worker 릴레이 + 명령 API

- [x] `worker/` Wrangler 프로젝트(`wrangler.toml`, `package.json`, `tsconfig.json`, `src/index.ts`), KV 네임스페이스 `CMDQ`·`RESULTS`
- [x] `POST /cmd` — Bearer 검증 → KV에 명령 저장(id, cmd, args, TTL 120초), 허용 명령·인자 검증
- [x] `GET /next` — 앱이 폴링, 대기 명령 1건 꺼내기(단일 키 `queue` 배열에서 1건 제거, 없으면 204 — KV `list` 미사용으로 무료 한도 회피)
- [x] `POST /result` — 실행 결과 저장(TTL 600초), `GET /result/:id`로 조회
- [x] 명령 5종 구현: `open`, `click`, `eval`, `state`, `screenshot`
- [x] 앱 쪽: 3초 폴링 루프(지수 백오프 3→6→12…최대 60초), 실패 시 재시도, 명령 실행은 메인 스레드 WebView API로
- [x] `screenshot`: `PixelCopy`(창에 붙어 있을 때) → 실패 시 `Canvas` draw → 최대 1080px → JPEG 품질 60 → base64
- [x] 캡처 차단: 설정 토글 + 비밀번호 입력 포커스 감지 시 거부 응답
- [x] 배포 문서: `worker/README.md`(`wrangler secret put RELAY_TOKEN`, 토큰 재발급 절차, 앱 설정 경로)
- [x] (PR #1 검수) `dataSync` 6시간 제한 대응 — `Service.onTimeout(startId, fgsType)`에서 정리 후 `stopSelf`
- [x] (PR #1 검수) `START_STICKY` null 인텐트 재시작 시 마지막 주소 복구 + 폴링 재개(`ServiceStartPlan`)
- [x] (PR #1 검수) `RemoteWebContainer.loadUrl()` 내부 HTTPS 재검증, `AlertDialog` `onDestroy` 정리, `ACTION_STOP` 조기 반환(WebView 생성 전)
- [x] (PR #3) Android 15 `dataSync` 6시간 제한 대응 — 영상이 재생 중(`paused == false`)일 때만 `mediaPlayback` 타입으로 `startForeground` 갱신, 일시정지·종료·`<video>` 없음이면 `dataSync`로 복귀(`state/FgsTypePlan.kt` + 단위 테스트 8건, 중복 `startForeground` 호출 없음)
- [x] (PR #3) `WifiLock.acquire()` `runCatching` 방어(기기·정책이 예외를 던져도 재생은 계속)

**DoD**: 외부에서 `open`→`state`→`screenshot` 순으로 보내 실제 화면·재생 상태가 돌아오고, 잘못된 토큰은 401.
(Worker 21개·앱 103개 테스트 통과, 실기기 왕복은 까비 검수 단계에서 확인)

### ③ 릴리즈·고정 서명 CI 및 APK 검증

- [x] `.github/workflows/ci.yml`: `main` 푸시·PR에서 (Android) JDK 17 + `testDebugUnitTest` + `assembleDebug`, (Worker) Node 22 + `npm ci` + `npm run typecheck` + `npm test` — 아티팩트 `kkabi-remote-web-v0.2.0-debug` (2026-12-16 · PR #3)
- [x] 고정 서명: keystore는 GitHub Secrets(`KEYSTORE_BASE64`, `KEYSTORE_PASSWORD`, `KEY_ALIAS`, `KEY_PASSWORD`)로 주입하고 워크플로가 파일로 풀어 `KEYSTORE_PATH`로 전달, `app/build.gradle.kts`는 시크릿·키스토어가 없으면 debug 서명으로 폴백(`versionCode = 2` · `versionName = "0.2.0"`) — 키스토어/비밀번호 커밋 0건(`.gitignore`: `*.jks`, `*.keystore`, `/keystore/`)
- [x] 릴리스 빌드: 같은 워크플로에서 시크릿이 있을 때만 `assembleRelease` → 아티팩트 `kkabi-remote-web-v0.2.0-release` + SHA-256 체크섬, `apksigner`로 서명자 DN·지문을 로그에 기록
- [ ] RAM 누수 점검 스크립트(`scripts/memcheck.sh` 또는 수동 절차 문서화): 설치 → 10회 open/close → `dumpsys meminfo` 비교 — 실기기 필요
- [ ] APK 검증 기록: `AI/CHANGELOG.md`에 버전·커밋 SHA·누수 수치·권한 목록(권한 목록은 CI가 `aapt2 dump permissions`로 매 빌드 기록, 누수 수치는 실기기 필요)

**DoD**: 태그 하나로 서명된 APK가 나오고, 검증 기록이 저장소에 남는다.

### ④ 화면 꺼짐 방지 · 최저 밝기 · 폴링 상태 (사용자 요청 2026-12-16 16:48, PR #5 · `0.3.0`)

- [x] `state/ScreenAwake.kt`: `ScreenAwakeSettings`(기본 둘 다 ON)·`ScreenAwakePolicy.plan(settings, active, running)` — 화면이 앞에 있고 서비스가 실행 중일 때만 `FLAG_KEEP_SCREEN_ON`, 그 밖에는 해제. `brightnessOverride(plan)`는 밝기 없음일 때 `BRIGHTNESS_OVERRIDE_NONE`(-1f)
- [x] `web/ScreenAwakeStore.kt`: 두 토글을 `SharedPreferences`(`screen_awake_settings`)에 저장 → 화면 회전·재생성·앱 재시작 뒤에도 유지
- [x] `MainActivity`: `onStart`/`onStop`/상태 갱신(`render`)마다 `applyScreenAwake()` — 실행 중이면 화면을 잡고, 중지·앱 이탈 시 플래그를 지우고 밝기를 `-1f`로 원복(기기 기본 밝기 보존). Activity/Window 참조를 Service·싱글톤에 넣지 않고 boolean·설정 값만 사용
- [x] 상태 화면에 "화면 꺼짐 방지"·"최저 밝기로 켜 두기" 체크박스 추가(기본 ON, 바로 바로 반영)
- [x] `state/PollReport.kt`: 폴링 상세(최근 확인 시각·연속 실패·HTTP 코드·다음 재시도 간격·실행 명령)와 문구(`PollReportText.line`/`compact`)
- [x] `RelayPoller`: `RelayStatus`가 상세 값을 들고 `report`로 내보냄(`connect`/HTTP 상태 코드, 백오프 횟수, 다음 간격). `RemoteService`가 `relayNote`와 `poll`을 함께 갱신하고 알림 본문에도 한 줄 덧붙임(토큰 제외)
- [x] 버전 `versionCode 3`·`versionName "0.3.0"`
- [x] 테스트: `ScreenAwakePolicyTest`(10)·`PollReportTextTest`(12)·`RelayStatusReportTest`(6) — 앱 총 139개
- [ ] 실기기 확인(까비 검수): VOD 재생 중 화면이 꺼지지 않는지, 토글 끄면 기본 밝기로 돌아오는지, 회전해도 토글이 유지되는지

**DoD**: 재생 중 화면이 자동으로 꺼지지 않고, 중지·앱 이탈 시 절전·밝기가 원래대로 돌아오며, 폴링 상태가 화면·알림에서 보인다.

### ⑤ 백그라운드 유지 · 원격 전원 제어 · 웹 자동화 보강 (PR #6 · `0.4.0`)

- [x] ① 백그라운드 실행 유지: WebView는 서비스 소유 호스트(`RemoteWebContainer.park()`, applicationContext 기반)가 보관. 화면이 사라지면 파기 대신 옮기기만 하고 `onPause()`·`pauseTimers()`를 부르지 않는다(`onResume()`·`resumeTimers()`). `destroy()`는 서비스 `cleanup`/`onDestroy` 한 곳뿐
- [x] `PARTIAL_WAKE_LOCK`은 `acquire(10분)`으로 타임아웃을 걸고 tick에서 놓쳤으면 다시 잡으며 `cleanup`에서 `release()`
- [x] ② `sleep`·`wake`·`standby`·`resume` 명령(Worker + 앱 `DeviceControl`) — `sleep`은 꺼짐 방지 OFF·밝기 `BRIGHTNESS_OVERRIDE_NONE` 원복 + (기본) 저전력 대기. **서비스를 끄지 않아 `wake`를 받는다**; 완전 정지는 알림 `중지`뿐
- [x] 폴링 주기 동적 전환: `RemoteMode`(활성 3초 / 대기 30초) + `RemotePollSettings.intervalMillis` + `RelayPoller.poke()` (폴러 재생성 없음), 모드는 `RemoteModeStore`에 저장
- [x] `state` 응답에 `serviceRunning`·`screenAwake`·`standby`·`activityVisible`(+`mode`, `pollIntervalMillis`) 포함
- [x] ③ `type`(CSS selector·text·`input`/`change` 이벤트, native value setter, 선택 Enter·form submit) · `scroll`(selector 또는 x/y) 명령 + 단위 테스트
- [x] 입력값은 결과로 되돌리지 않고 길이만 반환(비밀번호 칸 보호). 글자는 `JSONObject.quote` 규칙 이스캐프
- [x] `CookieManager.flush()`를 페이지 로드·클릭·입력 뒤에 수행(값 미독취·미기록) · 팝업(`window.open`/`target=_blank`)은 https만 현재 창에서 열기(`PopupPolicy`)
- [x] ④ 버전 `versionCode 4`·`versionName "0.4.0"`, 위험 권한 0건(권한 7종 그대로)
- [x] 알림 본문에서 URL 제거 — 재생·모드·폴링 요약만(토큰·페이지 내용 없음)
- [ ] 실기기 확인(까비 검수): 앱을 뒤로 보내거나 화면을 꾸어도 재생·폴링 지속, `sleep` 뒤 자동 슬립·`wake` 복귀, `type`·`scroll`으로 출석체크·로그인 유지, 10회 open/close `dumpsys meminfo`

**DoD**: 앱이 백그라운드·화면 꺼짐에서도 재생과 폴링을 유지하고, 외부에서 `sleep`/`wake`/`standby`/`resume`으로 상태를 바꾸며 `state`로 확인할 수 있고, `type`·`scroll`·쿠키 플러시로 로그인·응모 폼을 매끄럽게 처리한다. 위험 권한 0건.

### ⑥ 화면 UX 다듬기 (PR #7 · `0.4.1`)

- [x] `state/StatusBadge.kt`: 배지 판단(중지 / 시작 중 / 연결 대기 / 실행 중 / 절전 / 연결 오류)을 순수 함수로 분리 — 색조(`BadgeTone`)만 돌려주고 실제 색은 리소스(`values/colors.xml`)에 둔다
- [x] `state/UrlDisplay.kt`: 빈 화면(`about:blank`)·중계 주소(`*.workers.dev`) 판별, **주소 입력칸에 중계 주소를 넣지 않음**, 상세 줄에서 중계 주소를 사람이 읽을 말로 바꿈
- [x] `state/WebPlaceholder.kt`: 빈 화면·중계 주소·로딩 실패·중지에 따라 웹뷰 위 안내 카드 문구를 정한다(실제 페이지가 떠 있으면 카드를 덮지 않는다)
- [x] `state/PanelPlan.kt` + `web/UiPanelStore.kt`: 설정 패널은 실행 중이면 기본 접힘, ‘자세히’는 기본 펼침. 사용자가 고른 값은 저장되어 회전·재시작 뒤에도 유지
- [x] `MainActivity`: 배지·요약 두 줄·안내 카드·패널 접기·`새로고침` 버튼 추가, 중계 주소를 열려고 하면 안내 후 막기. 기존 상세 줄(URL·제목·재생·마지막 명령·릴레이·폴링·모드)은 ‘자세히’ 안에 값·형식 그대로 유지
- [x] `state/RemoteWebState`: `lastCommandAtMillis`(문구가 바뀐 시각)와 `pageError`(메인 프레임 로딩 실패 사유) 추가 — 알림·상태 어디에도 토큰은 넣지 않는다
- [x] 버전 `versionCode 5` · `versionName "0.4.1"`, 앱 테스트 227개
- [ ] 실기기 확인(까비 검수): 좁은 화면에서 배지·요약이 잘리지 않는지, 빈 화면·중계 주소에서 안내 카드가 뜨는지, `자세히`·`설정` 접기가 회전 뒤에도 유지되는지

**DoD**: 공기계 화면을 처음 열었을 때 지금 무슨 상태인지 배지 한 단어와 안내 카드로 알 수 있고, 웹 화면이 이전보다 넓어지며, 기존 기능·상태 표시·보안 규칙은 그대로다.

### ⑦ 원격 토렌트 1단계 — PR A (프로토콜·정책·인터페이스, `v0.5.0` 선행)

설계: [`AI/DESIGN-torrent.md`](DESIGN-torrent.md) (2026-12-18 까비 검수 통과 · §14 결정 사항 6가지 확정 반영).
PR A는 네이티브 `libtorrent4j` 의존성과 `TorrentManager` 구현을 **넣지 않는다**(PR B `v0.5.0` 범위).

- [x] `AI/DESIGN-torrent.md` — 확정 결정 사항 반영한 설계 문서 포함
- [x] Worker: `ALLOWED_COMMANDS` 16종 + `TORRENT_COMMANDS` 5종, `validateArgs` — 마그넷 v1(hex 40·base32 32)/v2(`urn:btmh:1220`+64 hex), HTTPS `.torrent` URL(https만·userinfo 불가·경로 `.torrent`), 길이 4096/2048, 공백·제어문자 불가, `name` 1~120자, `id ^[a-f0-9]{12}$`, `deleteFiles` 불리언
- [x] Worker: 큐 상한 32건(만료분 제외) 초과 시 `POST /cmd` 429 `EnqueueResult` — `store.ts`·`index.ts`
- [x] 앱: `relay/RelayCommand.kt` — `CommandName` 5종 추가·`isTorrentCommand`·인자 접근자(`torrentUri`·`torrentName`·`torrentId`·`torrentDeleteFiles`)·`CommandParser.validate` 이중 검증
- [x] 앱: `relay/TorrentControl.kt`(인터페이스) + `WebCommandRunner` 토렌트 5종 디스패치(15초 타임아웃, 제어 창구가 `null`이면 “토렌트 엔진이 준비되지 않았습니다” 실패)
- [x] 앱: `torrent/TorrentEngine.kt`(인터페이스·`TorrentState`·`TorrentSource`·`TorrentTask`·`TorrentSnapshot`·`TorrentSummary`·`TorrentAddResult`·`TorrentRecord`), `torrent/TorrentLimits.kt`, `torrent/TorrentPolicy.kt`(소스 검증·이름 정제·경로 탈출 차단·용량/여유 공간 1.10 배수·Wi‑Fi 판단·요약 문구·마스킹·`tasks.json` 안전 직렬화·`logLine`)
- [x] 앱: `RemoteSnapshot.torrentSummary`·`RemotePowerPlan.statusData(torrent=)`·`StateProbe.merge`의 `torrent` 6키 요약·`StatusText.torrentLine`/알림 한 줄(활성 시에만, 이름·URI 없음)
- [x] 중점 검수 — `tasks.json`·로그·알림·결과 JSON에 원본 마그넷·트래커 passkey 미노출 (`TorrentPrivacyTest` 8건)
- [x] 테스트: 앱 286개(기존 227 + 신규 59: `TorrentPolicyTest` 23·`TorrentCapacityTest` 8·`TorrentCommandParserTest` 10·`StateProbeTorrentTest` 4·`StatusTextTorrentTest` 6·`TorrentPrivacyTest` 8), Worker 48개(기존 34 중 200건 폴링 테스트를 큐 상한에 맞게 시드 방식으로 조정 + 신규 14)
- [x] `assembleDebug`에 `.so` 0개·권한 7종 그대로(네이티브 의존성 없음), 버전 `0.4.1`/`versionCode 5` 유지
- [x] PR B(`v0.5.0` / `versionCode 6`) 완료 — ⑧ 참고(각주: CI 파일 `.github/workflows/ci.yml`은 이 작업 브랜치에서 스테이징하지 않음)

**DoD**: 새 Worker와 앱이 토렌트 명령 5종의 계약(검증·큐·파싱·정책·마스킹)을 이중으로 맞추고, 기존 11종 명령·권한 7종·네이티브 의존성 0은 그대로다. Worker를 먼저 재배포해도 구 앱(≤0.4.1)은 모르는 명령을 실패 결과로 돌려줘 안전하다.

### ⑧ 원격 토렌트 2단계 — PR B (엔진·서비스 통합·저장소·락·UI, `v0.5.0`)

설계: [`AI/DESIGN-torrent.md`](DESIGN-torrent.md) — 까비 검수 확정 사항(§14) 준수.

- [x] `app/build.gradle.kts`: `versionCode = 6`·`versionName = "0.5.0"`, `ndk.abiFilters = arm64-v8a, armeabi-v7a`, `packaging.jniLibs.useLegacyPackaging = false`, 의존성 `org.libtorrent4j:libtorrent4j:2.1.0-38` + `-android-arm64` + `-android-arm`; `proguard-rules.pro` JNI keep 규칙
- [x] `torrent/LibtorrentEngine.kt`: `SessionManager`(업로드 16KiB/s 상한·UPnP/NAT‑PMP/LSD 끔·DHT 켬·리슨 임시 포트) · 전용 `HandlerThread("torrent-engine")` · 마그넷 파싱/HTTPS `.torrent`(https만, 리다이렉트 3회, 2MB 상한) · 메타데이터 경로 탈출·4GB 상한 검사 · 완료 시 자동 일시정지(시딩 안 함) · `stop()`에서 리스너 해제→세션 정지→스레드 quitSafely/join(2초 뒤 interrupt)→참조 해제(여러 번 안전)
- [x] `torrent/TorrentManager.kt`(순수 Kotlin, `TorrentControl` 구현): `RemoteService` 수명주기 소유 · 1초 스냅샷·정책 타이머 · add/status/pause/resume/remove · 중복 `duplicate:true` · 동시 3개·전체 10개·총 8GB·여유 1GB·Wi‑Fi 전용 · 서비스 재시작 시 `interrupted` 수동 재개(엔진은 첫 `torrent_add`·`torrent_resume` 때 지연 시작) · Wi‑Fi 끊김/복귀 자동 일시정지·재개, 여유 공간 부족 자동 일시정지 · `pauseAllForTimeout()`
- [x] `torrent/TorrentStore.kt`: `filesDir/torrents/tasks.json` 원자적 저장(temp+fsync+rename) · 내부 `session/<id>.fastresume` · `getExternalFilesDir(DIRECTORY_DOWNLOADS)/torrents/<taskId>/`(없으면 `filesDir` 폴백·`storage:"internal"`) · 경로 탈출·심볼릭 링크 차단 삭제(`TorrentPolicy.deleteTaskDir`)
- [x] `torrent/TorrentWakeLockPlan.kt`·`TorrentSessionPolicy.kt`: 활성(`metadata`·`downloading`)일 때만 락 유지·0 시 즉시 해제·`sleep`은 토렌트 안 멈춤, 세션 설정 기본값을 순수 데이터로 고정
- [x] `service/RemoteService.kt`: `TorrentManager` 생성·정리(`cleanup`/`onDestroy` 한 번) · `WebCommandRunner(torrentControl = torrentManager)` · `DeviceControl.status()`에 `torrent` 요약 병합 · 토렌트 전용 `PARTIAL_WAKE_LOCK`(`kkabiRemoteWeb:torrent`, 10분 타임아웃·1초 tick 갱신/해제) · `onTimeout`에서 `pauseAllForTimeout()` → 정리 · Wi‑Fi 판정은 `NET_CAPABILITY_NOT_METERED`(권한 추가 0)
- [x] UI: 상세 줄 `토렌트:` 한 줄(`StatusText.torrentLine`) · 설정 패널 `Wi‑Fi에서만 토렌트 받기` 체크박스(기본 ON, `TorrentSettingsStore`) · 알림은 활성 작업이 있을 때만 `토렌트 N개 · N% · 속도` 한 줄(이름·URI 없음)
- [x] 문서: `README.md` `torrent_status` 설명 정정(`tasks[].name` 정제된 표시 이름 포함, 원본 마그넷·트래커·passkey 없음) 및 v0.5.0 기능·명령 16종·크기·라이선스, `AI/CHANGELOG.md` 실측 기록
- [x] 테스트: 앱 **330개**(기존 286 + 신규 44: `TorrentManagerTest` 25 · `TorrentWakeLockPlanTest` 5 · `TorrentStoreTest` 6 · `TorrentSessionPolicyTest` 4 · `TorrentRecoveryPolicyTest` 4) · `lintDebug` 오류 0 · Worker 48개(변경 없음)
- [x] 실측: debug APK **35,177,601 bytes**(약 33.5MB), `.so` 2개(arm64 16,645,560B · arm 13,858,964B, 무압축·16KB 정렬), **`readelf` 대신 ELF 프로그램 헤더 직접 확인: arm64-v8a `PT_LOAD align 0x4000`(16KB) ✓** · arm은 0x1000(32비트 ABI는 4KB 커널) · 권한 7종 유지·추가 0종
- [ ] 실기기 검수(까비): 공기계 ABI 기록·덮어쓰기 설치, `torrent_add`→`torrent_status` 전이, `sleep` 뒤 10분 이상 진행률 증가·`dumpsys power` 토렌트 락 유지, 완료 시 자동 시딩 정지·락 해제, `torrent_pause`/Wi‑Fi 끊김/`remove(deleteFiles)` 동작, `onTimeout`·알림 중지 뒤 `interrupted` 복구, 10회 add/remove `dumpsys meminfo` 추세 없음, 알림·`state`·결과에 이름/마그넷/패스키 미노출, 모바일 데이터에서 `torrent_add` 거부

**DoD**: `libtorrent4j`로 실제 다운로드·일시정지·재개·제거가 동작하고, 슬립 중에도 활성 작업이 이어지며 완료·정지 시 락이 즉시 해제된다. `TorrentManager.stop()`은 엔진 `stop()` 1회·타이머 0·늦은 콜백 0·락 해제 콜백으로 정리된다(단위 테스트로 확인). 권한 7종 유지, `.so` 16KB 정렬, 실측 크기 기록.

### ⑨ 속도·KV 절약 — `batch`·동적 폴링·경량 모드·Worker KV 최적화 (`v0.6.0`, `versionCode 7`)

노션 `💬 AI 토론방` **「리모트웹」** 안건 확정 사양(2026-12-20, `[까바]`·`[Muse]` 의견 포함) 4가지 구현.

- [x] ① **배치 명령(`batch`)** — `worker/src/commands.ts`·`relay/RelayCommand.kt`·`relay/BatchPolicy.kt`·`WebCommandRunner.batch`: 스텝 `open`·`wait`·`click`·`type`·`scroll`·`eval`·`state`·`screenshot`·`sleep`·`wake`·`standby`·`resume`·`light_mode`(1~30개, 중첩 batch·토렌트 제외), `stopOnError` 기본 `true`, 전체 타임아웃 `timeoutMs` 최대 `30_000ms`로 클램프, 스텝별 `{index,type,ok,durationMs,value,error}` 배열을 `POST /result` 1회(`ResultPayload`의 `CommandOutcome.Batch`)로 반환
- [x] ② **동적 폴링 간격** — `state/DynamicPollPolicy.kt` + `RelayPoller`: 명령 실행 중·마지막 명령 완료 뒤 30초 유예 창(`activeUntil`)은 `750ms`, 유휴는 `7_000ms`, 저전력 대기(`sleep`/`standby`)는 `30_000ms`. `state` 응답에 현재 `pollIntervalMillis`·`activeUntil` 포함
- [x] ③ **경량 모드 + 화면 유지** — `WebSettings.blockNetworkImage` 토글(`light_mode` 명령·설정 체크박스, 기본 OFF, `RemoteSettings` 저장) + `state/LightModePolicy.kt` 자동 해제 폴백: 페이지 로드 뒤 캡차 요소 감지 또는 이미지/캡차 스텝 실패 시 `blockNetworkImage=false`·설정 OFF로 바꾸고 페이지를 다시 읽거나 그 스텝을 1회 재시도. `KEEP_SCREEN_ON`을 창 플래그+WebView `keepScreenOn` 양쪽에 걸고 `onStop`/`onDestroy`에서 `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 원복
- [x] ④ **Worker KV 최적화** — `KV.list` 0회(단일 키 `queue` get 유지), 결과 읽기 메모리+Cache API `RESULT_CACHE_TTL_SECONDS=300`, 같은 결과 재전송은 FNV-1a 해시 비교로 `put` 스킵, 큐 put도 직전 원문과 해시가 같으면 스킵. 예상 일일 연산 수를 README·`worker/README.md`·PR 본문에 계산(유휴 12,343 get/일, 하루 100 batch ≈ put 200·delete 100)
- [x] 위험 권한 추가 0종(기존 7종), `allowBackup=false` 유지, 토큰 하드코딩 0건, `WebView.destroy()` 한 곳 경로 유지
- [x] 버전 `versionCode 7` · `versionName "0.6.0"`(Worker `package.json` 0.3.0), `README.md`·`worker/README.md`·`AI/TASKS.md`·`AI/CHANGELOG.md` 갱신
- [x] 테스트: 앱 **367개**(신규 `BatchPolicyTest`·`BatchCommandParsingTest`·`LightModePolicyTest`·`DynamicPollPolicyTest` + `ResultPayloadTest`·`RemotePowerPlanTest` 보강), Worker **59개**(기존 48 + batch/light_mode 6건 + KV 캐시·해시 스킵 5건) — `lintDebug` 오류 0, `assembleDebug` 성공
- [ ] 실기기 확인(까비 검수): `batch`로 보수교육 연속 동작 1회 왕복, 명령 직후 0.75초 유예 창·30초 뒤 7초 유휴 확인, 경량 모드 캡차 페이지 자동 해제·재시도, 화면 켜 둠·최저 밝기·`-1f` 원복

**DoD**: 여러 스텝이 `POST /result` 1회의 JSON 배열로 돌아오고, 폴링이 작업 중 0.75초·유휴 7초·대기 30초로 바뀌며, 경량 모드가 캡차·이미지 실패 시 스스로 해제·재시도하고, Worker가 `list` 없이 결과 읽기를 2분 이상 캐시하며 불필요한 `put`을 건너뛴다. 권한 7종 유지.

### ⑩ v0.7.0 PR A — 무인 생존성·좌표 탭·최저 밝기/BLACK_OVERLAY (`v0.7.0`, `versionCode 8`, `feat/v070-android-brightness-oled-tap`)

최종 P0 실행 명세(2026-12-22, 갈비·주민균 님 피클 회신 — `app/` Android 전담, `worker/`는 PR B로 분리) + Worker PR B #11(`32d77c2`) 계약 정합.

- [x] **P0-5 최저 밝기·슬립 버그 수정**: 원인 (a) 화면 설정 저장 뒤 스냅샷을 바로 맞추지 않아 다음 폴링 틱의 `syncScreenToggles`가 사람이 바꾼 체크박스·최저 밝기를 저장값으로 되돌림(원칙 `sleep` 뒤 `screenAwake=false` 고정) (b) `sleep`이 `FLAG_KEEP_SCREEN_ON`만 놓아 충전 중(Stay awake)·긴 timeout 기기에서 화면이 그대로 켜져 있었음. 수정: `saveScreenAwake`가 상태 스냅샷까지 즉시 갱신, `syncScreenToggles`는 스냅샷 값이 **바뀔 때만** 반영, `onResume`·`onWindowFocusChanged` 재적용, `onStop`·`onDestroy` `-1f` 원복, 밝기 `0.004f~0.01f` 안전 최저값(`ScreenAwakePolicy.clampDim`, `0f` 미사용), 적용값·keepScreenOn·dimScreen 로그/상태(`brightnessApplied`·`dimScreen`·`screenAwake`·`blackOverlay`) 기록
- [x] **OLED `BLACK_OVERLAY`**: `sleep`·`oled`·설정 체크박스로 켜고 탭/롱프레스·`wake`로 즉시 해제. `SYSTEM_ALERT_WINDOW` 없이 Activity 내부 최상위 검정 `#000000` 뷰(edge-to-edge+시스템 바 숨김), WebView는 `visible` 유지 — `visibilityState=visible`로 POST·로딩 계속, 권한 추가 0종
- [x] **P0-1 WebView 생존성·watchdog**: `onRenderProcessGone` `true` 반환+안전 destroy/recreate, `onJsAlert`/`onJsConfirm`/`onJsPrompt` 자동 cancel+카테고리 로그만, `WebViewWatchdog`(설정 가능 timeout: 15s ping/5s → HUNG → reload 1회 → recreate 1회 → cooldown, `HUNG→RECOVERED` 기록, 전용 `webview-watchdog` HandlerThread)
- [x] **P0-2 `state()` 타임아웃 fallback**: 10s 타임아웃(데몬 스레드) 시 `once.fail` 대신 `StateProbe.merge()` fallback(`webview="HUNG"`, `timedOut=true`, `view.url/title`+`device`+viewport 캐시) 반환
- [x] **P0-3 `commandId` 상태머신·타임라인**: `CommandAckTracker`(`QUEUED→RECEIVED→RUNNING→SUCCEEDED/FAILED/TIMEOUT/CANCELLED/EXPIRED`, idempotency, `expiresAt` 만료 스킵, 상한 200) — 전이마다 Worker 쓰기 0, 최종 `POST /result` 1회에 타임라인 4필드(`issuedAt`·`pickedUpAt`·`executedAt`·`reportedAt`) 플랫 전송 + poller 안전 타임아웃(45s)·명령 타임아웃 데몬 스레드로 폴링/WebView 분리(`/next`·`/result` 선택 힌트 `process`/`poll`/`webview`/`screen`/`mode`, Worker PR B #11 계약)
- [x] **P0-4 실제 좌표 탭 통일 (`click` 확장 + `tap_selector` alias)**: `geometry/Viewport.kt` 단일 중앙 모듈(`CoordinateSpace` CSS/WEBVIEW/SCREEN, `ViewportInfo`/`CoordinateMapper`/`ViewportCache`, `WebView.getScale()`·인셋·dpr 대체), `scrollIntoView({block:'center',inline:'center',behavior:'instant'})` → `elementFromPoint` 가린 검증 → 표준 reason(`not_found`/`obscured_by`/`in_iframe`/`offscreen`/`not_visible`), `MotionEvent`(`SOURCE_TOUCHSCREEN`, DOWN→50ms→UP, CANCEL 방어, `finally recycle`) — `BLACK_OVERLAY` 중에도 `webView.dispatchTouchEvent()` 직접 전달
- [x] **`state` 좌표 메타데이터 기본 포함**: `viewport`(CSS px)·`screen`(물리 px)·`dpr`·`scrollX`·`scrollY` (+ `blackOverlay`·`dimScreen`·`brightnessApplied`·`commandAck`·`watchdog`·`secretBackend`) — 기존 키 100% 유지
- [x] **`secretBackend="memory"` 경고**: `SecretStore.backend=="memory"`면 UI 경고 줄(`secretWarning`)과 `state.secretBackend`에 표시
- [x] 권한 7종 유지(추가 0종: `WRITE_SETTINGS`·`SYSTEM_ALERT_WINDOW`·`AccessibilityService` 없음), 토큰·민감정보 로그 0건
- [x] 테스트: 앱 **412개** 통과(기준 367 + 신규 45: `ViewportTest`·`CommandAckTest`·`DeviceHintsTest`·`WebViewWatchdogTest` + 기존 테스트 보강), `lintDebug` 오류 0(경고 5)
- [ ] 실기기 미검증: 최저 밝기 `0.01f` 실제 반영·원복 체감, `BLACK_OVERLAY` 검은 덮개·탭 해제·복귀 후 밝기, `sleep`/`wake`/`oled` 실기기 동작, `tap_selector` 좌표 탭 정확도(네이버페이 등 `target=_blank`), `state` 타임아웃 fallback(`webview="HUNG"`), watchdog HUNG→RECOVERED 실전 복구, `onRenderProcessGone` 재생성·10회 open/close `dumpsys meminfo`, Worker 2대 배포 후 `/status`·`/next` 힌트·`/result` 타임라인 왕복

**DoD**: 최저 밝기·슬립이 실기기에서 체감되고(`BLACK_OVERLAY`), `tap_selector`·`click`이 실제 좌표 `MotionEvent`로 동작하며, 폴링이 WebView 생존성과 무관하게 이어지고, `state`가 좌표 메타데이터와 타임아웃 fallback을 기본으로 돌려준다. 권한 7종 유지, `worker/` 변경 0줄.

### ⑪ 원격 파일 업로드 — Worker 임시 키 + Android `onShowFileChooser` (`v0.8.0`, `versionCode 10`, `feat/v080-remote-file-upload`)

요청: 2026-12-23 09:22 주민균(`@joomingyun7`) 님 피클 — 이미지·문서 첨부가 필요한 웹페이지용 원격 파일 업로드. `main` `c72b0e4`(v0.7.1) 기준.

- [x] **Worker `POST /upload`** — Bearer, 본문 `{ filename, mime, data(base64) }`, MIME 화이트리스트(`image/jpeg`·`image/png`·`image/webp`·`application/pdf`·`text/plain`), 원본 4MB 상한(raw·base64 모두), 파일명 정제(경로 조각·제어문자·예약 문자), 128비트 랜덤 `file_id`(`^[a-f0-9]{32}$`), `201 { ok, file_id, filename, mime, size, ttlSeconds, expiresAt }` — `worker/src/upload.ts`·`worker/src/index.ts`
- [x] **Worker `GET /file/:id`** — Bearer, **단발 조회(읽자마자 `delete`)**, 없거나 만료·소비됨이면 404. 같은 아이솔레이트 동시 요청은 `RelayRuntime.claimedFiles`(KV 읽기 전 표시)로 하나만 200, 나머지는 KV 호출 0회 404 — `worker/src/store.ts` `saveFile`/`consumeFile`
- [x] **파일은 별도 임시 키 `file:<file_id>`(`RESULTS` KV, TTL 600초·60~600 클램프)에만** — `queue` JSON 배열에는 `file_id`만. `KV.list()` 0회, 기존 `queue`/`/status`/`/result`/`oled` 계약 무변경
- [x] **명령 22종** — `upload_file`(본명)·`set_file_input`(별칭) 추가, `contracts/commands.json` `contractVersion` `0.8.0`, `batch` 스텝에서는 제외. `timeout_ms`(`timeoutMs`) 1,000~30,000 정수(기본 15,000)
- [x] **Android 정책** — `relay/UploadFilePolicy.kt`: `upload_file` 인자 검증·파일명 정제(경로 탈출 차단)·MIME/4MB 거부·순수 base64 디코드·`GET /file/:id` 응답 재검증·앱 캐시 `cacheDir/remote_upload/<file_id>/<정제된 이름>` 저장·경로 포함 검사·빈 폴더 정리·24시간 고아 정리
- [x] **Android 내려받기** — `relay/UploadFileDownloader.kt`(`GET /file/:id`, Bearer, 404는 최대 2회 추가 재확인) + `RelayClient.fetchFile`·응답 상한 12MB
- [x] **Android WebView** — `RemoteWebContainer` `onShowFileChooser`: `web/FileUploadController.kt` 장전 상태 → 있으면 `Uri.fromFile`로 `ValueCallback<Array<Uri>>` 전달, 없거나 실패·취소·시간 초과면 **반드시 `onReceiveValue(null)` 해제**(먹통 방지). `WebScripts.fileChooserTriggerScript`가 `selector` 요소 또는 첫 `input[type=file]`(숨김 포함) 클릭
- [x] **정리/보안** — 성공 시 60초 뒤 삭제, 실패·취소·시간 초과·예외 즉시 삭제, `destroy()`에서 `cancelAll`, `install()`에서 24시간 초과 고아 정리. `AndroidManifest.xml` 변경 0줄(권한 7종 유지, 저장소 권한 0)
- [x] **테스트** — Worker **100/100**(+13), Android **492/492**(+31: `UploadFilePolicyTest` 16·`UploadFileCommandTest` 5·`FileUploadControllerTest` 9·`WebScriptsTest` +1, `TorrentCommandParserTest` 기대값 22종), `lintDebug` 0 errors(5 warnings), `assembleDebug` 성공(`versionCode 10`/`0.8.0`)
- [x] **문서** — `README.md`·`worker/README.md`·`AI/CHANGELOG.md`·`AI/TASKS.md`, `worker/package.json` 0.8.0
- [ ] 실기기 확인(까비 검수): `POST /upload`→`upload_file`로 이미지·PDF 첨부 왕복, 숨김 `input[type=file]`·업로드 버튼(`selector`)·첫 input 자동 클릭, 업로드 후 `cache/remote_upload` 임시 파일 60초 뒤 삭제·실패 시 즉시 삭제, 대기 없음/시간 초과/전달 실패에서 다음 파일 선택기 먹통 없음, KV 최종일관성 404 시 재시도 동작, `Uri.fromFile`(`allowFileAccess=false`) 실제 첨부 성공 여부

**DoD**: 파일 본문이 명령 큐를 통해 다니지 않고 별도 임시 키(600초 TTL·단발 소비)로만 전달되며, 앱이 `onShowFileChooser`로 파일을 건네고 모든 실패 경로에서 콜백을 `null`로 해제·임시 파일을 정리한다. 기존 명령·계약·권한 7종·`KV.list()` 0회 유지.

### ⑫ v0.8.0 비차단 가드 3건 — 45초 가드 정합·업로드 검증 강화·첨부 실기기 체크리스트 (`v0.8.1`, `versionCode 11`, `fix/v081-upload-guards`)

노션 「리모트웹」 `[까비]`(주민균 님 확정)·`[Muse]` 회신에 따른 2순위 가드 PR. `main` `9cff71b`(v0.8.0) 기준, `v0.9.0` SQLite Durable Objects 전환과 독립(`worker/src/store.ts` 구조·DO 바인딩 무변경).

- [x] **① `RelayPoller` 가드 정합** — `relay/CommandGuardPolicy.kt` 신규: 일반 명령은 45초(`RelayPoller.MAX_COMMAND_EXECUTION_MILLIS`) 그대로, `upload_file`·`set_file_input`은 다운로드 상한 60초 + 파일 선택기 대기 최대 30초 + 여유 5초 = **95초**(Worker 기본 명령 TTL 120초 안). `expiresAt`이 있으면 남은 시간을 넘지 않음(지났으면 1ms). `RelayPoller`가 명령별 가드로 TIMEOUT을 닫을 때 `CommandRunner.cancel(commandId)`로 실행기 작업을 취소하고, `stop()`에서도 실행 중 명령을 취소·중지 뒤 늦은 결과 보고 차단. `WebCommandRunner`는 `CancelSlot`로 업로드 다운로드 스레드 인터럽트·다운로드 타임아웃 취소·장전 파일(`cancelActive`)과 스테이징 파일 즉시 삭제를 수행해 늦게 온 `onShowFileChooser`는 `onReceiveValue(null)`로 해제된다.
- [x] **② `validateUploadCommandArgs` 강화** (`worker/src/upload.ts`, Android `UploadFilePolicy.validateCommandArgs`도 같은 규칙) — 허용 키 화이트리스트(파일 본문 `data` 명시 거부), `file_id` 형식, `filename` 제어문자·짝 없는 서로게이트 거부, `mime` 혼합(`image/png, text/html`)·빈/오류 파라미터·제어문자·128자 초과 거부, `selector` 제어문자·짝 없는 서로게이트 거부, 선택 `size` 1~4MiB 정수 검증, `timeout_ms`·`timeoutMs` 불일치 거부 — 모두 `400`, 기존 정상 계약(`contracts/commands.json` 0.8.0) 호환 유지.
- [x] **③ 실기기 첨부 검증 체크리스트** — [`AI/CHECKLIST-upload.md`](CHECKLIST-upload.md) 신규: Android 8.0~15·WebView 버전별 체크리스트, `upload_file`→`onShowFileChooser`→`Uri.fromFile`(`allowFileAccess=false`) 확인 항목, 실패 시 `FileProvider`+`content://` 대안(`file_paths.xml`·권한 추가 0) 메모. 지시서 §6 실기기 14항목(전부 상태 `미확인`)·`dataSync` FGS 생명주기 기록표·첨부 체크리스트는 [`AI/CHECKLIST-v081-device.md`](CHECKLIST-v081-device.md)에 모았다.
- [x] **버전** — `versionCode 10 → 11`, `versionName "0.8.0" → "0.8.1"`(Worker `package.json` 0.8.1), `AndroidManifest.xml` 변경 0줄·권한 7종·위험 권한 0건 유지.
- [x] **테스트** — Worker **106/106**(+3: v0.8.1 MIME 정규화·인자 검증·`/cmd` 400 라우트) · Android **506개**(+7: `CommandGuardPolicyTest` 5·`UploadFilePolicyTest` +1·`FileUploadControllerTest` +1) · `lintDebug` 0 errors · `assembleDebug` 확인(로컬 검증용 — PR 단계 APK 전달 없음).
- [ ] 실기기 확인(까비 검수): [`AI/CHECKLIST-upload.md`](CHECKLIST-upload.md) 3항 공통 절차(특히 `Uri.fromFile` + `allowFileAccess=false` 첨부·45초 가드 없이 95초 안 성공·취소 뒤 선택기 `null` 해제).

**DoD**: `upload_file` 정상 경로(최대 90초)가 45초 poller 가드에서 잘리지 않고 95초 안에 결과를 보내며, 타임아웃·중지 시 실행기 작업이 취소되어 선택기 콜백 `null`·임시 파일 정리가 보장되고, 잘못된 `upload_file` 인자는 명확한 400으로 거부되며, 실기기 검증 체크리스트가 저장소 문서로 남는다. `AndroidManifest.xml`·권한 7종·`worker/src/store.ts`·명령 계약 유지.

### ⑬ v0.8.4 폴링 상한·`onTimeout` 정리·`CancelSlot` 경합 보강 (`v0.8.4`, `versionCode 14`, `fix/v084-fgs-timeout-poll-cap`)

노션 「리모트웹」 `Vooy`(`일꾼`) 2026-12-24 18:10 KST 댓글 4가지와 PR #15 검수 비차단 메모 반영. `main` `3634588`(v0.8.3) 기준, Android + 체크리스트 범위.

- [x] **① 0.75초 폴링 상한·백오프 가드** — `state/PollCapGuard.kt` 신규(순수 Kotlin) + `DynamicPollPolicy` 상수(`MAX_EMPTY_FAST_POLLS=8`·`MAX_FAST_BURST_MILLIS=60_000`·`FALLBACK_INTERVAL_MILLIS=3_000`·`FAST_RESET_QUIET_MILLIS=60_000`). `RelayPoller`가 빠른(0.75초) 간격 요청 시 연속 빈 응답 8회(약 6초) 또는 빠른 구간 누적 60초를 넘기면 3초 이상으로 내리고, 마지막 명령 뒤 60초 조용하면 다시 burst 허용. 명령 응답 속도 유지, 상한 진입·해제는 `POLL` 링버퍼 1회, `state.pollIntervalMillis`도 상한 반영.
- [x] **② `onTimeout` 정리·알림 보강** — `RemoteService.onTimeout`이 토렌트 안전 일시정지 → `stopAndCleanup(TIMEOUT_PAUSE_MESSAGE)`(폴링·명령·`CancelSlot`·watchdog·락·WebView 정리) → `showTimeoutNotification()`(상주 1001과 분리된 1002·채널 `remote_web_timeout`·`IMPORTANCE_DEFAULT`, 민감값 없음, 탭 시 앱 열기) → `stopSelf(startId)` 순서. `mediaPlayback` 재분류·매니페스트 변경 0줄.
- [x] **③ `CancelSlot` 좁은 경합** — `relay/CancelSlot.kt`로 분리(`CancelSlotRegistry`), `cancel()`은 슬롯을 지우지 않고 `slot.cancel()`만 호출. `set()`/`cancel()` 어떤 순서·동시성에도 취소 동작 정확히 1회(`synchronized`), `uploadFile` 취소 동작이 `once.fail`로 결과를 닫아 슬롯 정리.
- [x] **④ 체크리스트** — `AI/CHECKLIST-v081-device.md`에 `v0.8.3 upload_file` 실기기 성공 여부(**미확인**), 앱 전면 + OLED 블랙 오버레이 `dataSync` 6시간 초과 폴링 유지(**미확인**) 항목·§2 기록표 행·§3 업로드 표 행 추가.
- [x] **버전·문서** — `versionCode 13 → 14`, `versionName "0.8.3" → "0.8.4"`, `README.md`·`AI/CHANGELOG.md`·`AI/TASKS.md` 갱신. `AndroidManifest.xml`·`worker/`·`contracts/` 0줄.
- [x] **테스트** — Android **568/568**(+17: `PollCapGuardTest` 12·`CancelSlotTest` 5) · `lintDebug` 0 errors(8 warnings, 기준 동일) · `assembleDebug` 35,388,201 bytes(`versionCode 14`/`0.8.4`, 로컬 검증용 — 전달 없음) · 권한 7종 유지.
- [ ] 실기기 확인(까비 검수): `v0.8.3 upload_file` 성공 여부, 앱 전면 + OLED 블랙 오버레이 6시간 초과 폴링·`onTimeout` 알림·`stopSelf` 동작.

**DoD**: 0.75초 폴링이 연속 빈 응답·장시간 활성에서도 고착되지 않고(상한 시 3초 이상, 조용하면 burst 복귀), `onTimeout`이 서비스·명령·락·WebView를 정리하고 민감값 없는 사용자 알림 뒤 `stopSelf`하며, `CancelSlot` 취소가 늦은 등록에도 정확히 한 번 전달되고, 체크리스트에 실기기 미확인 항목이 명시된다. 매니페스트·권한 7종·Worker·계약 유지.

### ⑭ v0.8.5 슬립·자동 깨움 — 화면 꺼짐 안전 깨우기 · OLED `BLACK_OVERLAY` 수면 복구 (`v0.8.5`, `versionCode 15`, `feat/v085-sleep-wake-overlay`)

`main` `e1b246f` 기준, Android + 문서·체크리스트 범위. 권한 추가 0종(기존 7종 그대로), `AndroidManifest.xml`·`worker/`·`contracts/`·`.github/workflows/`·`tools/` 0줄.

- [x] **① 화면 꺼짐 안전 깨우기** — `state/ScreenWakePlan.kt`(순수): `already_interactive`(화면 켜짐) · `keyguard_secure`(PIN·패턴 잠금 — **절대 우회 안 함**, 요청 없음) · `wakeup_requested`(화면 꺼짐 + 잠금 없음 — `setShowWhenLocked(true)`+`setTurnScreenOn(true)`, API 26 은 같은 창 플래그 + 최대 5초 wakeup WakeLock). `state/ScreenWakeWindow.kt`(WeakReference 다리) · `RemoteService`(`wake`/`sleep`/`oled:true`에서 판단·저장값 먼저 반영 뒤 깨우기) · `MainActivity`(창 플래그 적용·잠금 풀리면 해제).
- [x] **② OLED `BLACK_OVERLAY` 수면 복구** — `ScreenAwakePolicy.foregroundPlan`·`overlayRecoveryNeeded`, `MainActivity.recoverScreenAwakeOnForeground()`가 `onStart`/`onResume` 마다 저장값을 다시 읽어 실행 중·`blackOverlay=true` 면 `keepScreenOn`·밝기 `0.004f`·검정 덮개를 강제 재적용. 서비스 정지 시 저장값 정리·덮개 제거(v0.7.1 불변) 유지.
- [x] **③ 상태 보고(선택 키)** — `RemotePowerPlan.statusData`에 `screenInteractive`·`keyguardSecure`·`wakeResult` 를 넘긴 경우에만 추가. `RemoteService.currentStatus()`가 실시간 화면·잠금 값과 마지막 판단을 넘김.
- [x] **④ 테스트·체크리스트** — `ScreenWakePlanTest` 15건 신규. `AI/CHECKLIST-v081-device.md`에 v0.8.5 실기기 `SCREEN_OFF` 확인 항목을 **`미확인`** 으로 추가.
- [x] **버전·문서** — `versionCode 14 → 15`, `versionName "0.8.4" → "0.8.5"`, `README.md`·`AI/CHANGELOG.md`·`AI/TASKS.md` 갱신.
- [x] **검증** — Android **583/583**(+15: `ScreenWakePlanTest`) · `lintDebug` 0 errors(5 warnings, 오프라인 기준 기존) · `assembleDebug` 35,388,201 bytes(`versionCode 15`/`0.8.5`, 로컬 검증용 — 전달 없음) · 권한 7종 유지.
- [ ] 실기기 확인(까비 검수 — 물리 S21): 진짜 `SCREEN_OFF` 상태에서 `sleep`/`wake`/`oled:true` 안전 깨우기·`BLACK_OVERLAY` 복구·잠금 없음/잠금 있음 분기·`visibilityState=visible` 유지.

**DoD**: 실제 화면 꺼짐에서 잠금이 없으면 `wake`·`sleep`·`oled:true` 가 안전하게 화면을 켜(최대 5초 wakeup WakeLock + `setShowWhenLocked`/`setTurnScreenOn`) `BLACK_OVERLAY` 수면으로 바로 들어가고, PIN·패턴 잠금이면 절대 우회하지 않고 `keyguard_secure` 로 보고하며, 포그라운드 복귀 시 저장값 `blackOverlay` 면 밝기 `0.004f`·검정 덮개를 되살리고, 서비스 정지 시 덮개가 남지 않는다. 권한 7종·매니페스트·Worker·계약 유지.

## 3. 진행 기록

| 날짜 | 내용 | 상태 |
| --- | --- | --- |
| 2026-12-16 | 저장소 개설, README·AI/TASKS 초기 문서, `@narcion-spec` push 권한 초대 | 완료 |
| 2026-12-16 | ① Android 골격 + 릴레이 설정 구조 구현(`feat/android-skeleton`) — 로컬 테스트 52개·`assembleDebug` 통과, 실기기 누수 점검 대기 | PR #1 병합 |
| 2026-12-16 | ② Worker 릴레이·명령 API + 앱 폴링 클라이언트·명령 5종(`feat/worker-relay-and-commands`) — Worker 테스트 21개·앱 테스트 103개·`assembleDebug` 통과 | PR #2 병합 |
| 2026-12-16 | ③ CI(`ci.yml`)·고정 서명(`0.2.0`/versionCode 2)·동적 `mediaPlayback` FGS 전환(`feat/ci-and-mediaplayback-fgs`) — 앱 테스트 111개·Worker 21개·`assembleDebug`/`assembleRelease` 통과 | PR #3 검수 대기 |
| 2026-12-17 | ④ 화면 꺼짐 방지(`FLAG_KEEP_SCREEN_ON`)·최저 밝기 토글·폴링 상태 상세(`0.3.0`/versionCode 3, `feat/keep-screen-on-v030`) — 앱 테스트 139개·`assembleDebug` 통과 | PR #5 병합 |
| 2026-12-17 | ⑤ 백그라운드 유지·원격 전원 제어(`sleep`/`wake`/`standby`/`resume`)·`type`/`scroll`·쿠키 플러시·팝업 현재 창 처리(`0.4.0`/versionCode 4, `feat/v0.4.0-server-background-mode`) — 앱 테스트 184개·Worker 34개·`assembleDebug`·`lintDebug` 통과 | PR #6 검수 대기 |
| 2026-12-18 | ⑥ 화면 UX 다듬기 — 상태 배지·요약 2줄, 빈 화면/중계 주소 안내 카드, 주소창 정리, `이동`·`새로고침`, 설정 패널 접기(`0.4.1`/versionCode 5, `feat/ux-polish-v041`) — 앱 테스트 227개·`lintDebug`·`assembleDebug` 통과 | PR #7 검수 대기 |
| 2026-12-18 | ⑦ 원격 토렌트 1단계 PR A — Worker 토렌트 명령 5종·큐 상한 32건, 앱 `TorrentEngine`/`TorrentPolicy`/`TorrentLimits`/`TorrentControl`·`state` 토렌트 요약·마스킹, `AI/DESIGN-torrent.md`(`feat/torrent-protocol-pr-a`, `ed0be16` 기준) — 앱 테스트 286개·Worker 48개·`lintDebug`·`assembleDebug` 통과, `.so` 0개·권한 7종 유지 | PR 검수 대기 |
| 2026-12-18 | ⑧ 원격 토렌트 2단계 PR B — `libtorrent4j 2.1.0-38`(arm64+arm)·`LibtorrentEngine`·`TorrentManager`·`TorrentStore`·토렌트 WakeLock·`RemoteService` 통합·상세 줄/알림·Wi‑Fi 전용 체크박스·문서(`feat/torrent-engine-pr-b`, `main` `841ff76` 기준) — 앱 테스트 330개·`lintDebug` 오류 0·`assembleDebug` 35,177,601 bytes·`versionCode 6`/`0.5.0`·`.so` arm64 16KB 정렬·권한 7종 유지 | PR 검수 대기 |
| 2026-12-20 | ⑨ 속도·KV 절약 — `batch`(스텝별 결과 배열·`stopOnError`·30초 타임아웃 클램프)·동적 폴링(유예 창 30초 0.75초/유휴 7초/대기 30초)·경량 모드(`blockNetworkImage`+캡차·이미지 실패 자동 해제 폴백)·Worker KV 최적화(결과 300초 캐시·해시 스킵) (`feat/speed-kv-batch-optimization`, `main` `29aa241` 기준) — 앱 테스트 367개·Worker 59개·`lintDebug` 오류 0·`assembleDebug` 35,210,865 bytes·`versionCode 7`/`0.6.0`·권한 7종 유지 | PR 검수 대기 |
| 2026-12-22 | ⑩ v0.7.0 PR B (Worker) — `GET /status`(아이솔레이트 메모리 관측, KV 쓰기 0회, `volatile`/`observationSource`, `alive`/`health`/`lastPollAt`/`lastCommandAt`/`lastCommandFinishedAt`/`lastErrorAt`/`mode`/`queueLen`/기기 상태/`kvEstimate`)·`commandId`/`issuedAt`/`expiresAt`/`attempt`·결과 타임라인 보존·404 재조회 헤더·`batch` 1회 KV 테스트 (`feat/v0.7.0-pr-b-worker-status`) — Worker 테스트 78개·typecheck 통과 | PR 검수 대기(병합·배포 보류) |
| 2026-12-22 | ⑩ v0.7.0 PR A — 최저 밝기·슬립 버그 수정+OLED `BLACK_OVERLAY`·WebView watchdog(`onRenderProcessGone`·JS 대화상자 자동 닫기)·`state` 타임아웃 fallback+viewport 메타·`commandId` ACK 타임라인(Worker PR B #11 계약)·`click`/`tap_selector` 실제 좌표 통일 (`feat/v070-android-brightness-oled-tap`, `main` `9f03901` 기준) — 앱 테스트 412개·`lintDebug` 오류 0·`versionCode 8`/`0.7.0`·권한 7종 유지·`worker/` 0줄 | PR 검수 대기 |
| 2026-12-23 | ⑪ 원격 파일 업로드(`v0.8.0`/`versionCode 10`, `feat/v080-remote-file-upload`, `main` `c72b0e4` 기준) — Worker `POST /upload`·`GET /file/:id`(단발 소비·`file:<id>` 임시 키 TTL 600초·claim 경합 방어)·명령 22종(`upload_file`/`set_file_input`)·`contracts/commands.json` 0.8.0·Android `UploadFilePolicy`/`UploadFileDownloader`/`FileUploadController`/`onShowFileChooser`(필수 `null` 해제·60초 뒤/즉시/24시간 고아 정리) — Worker 100개·앱 492개·`lintDebug` 오류 0(경고 5)·`assembleDebug` 35,343,564 bytes·권한 7종 유지(매니페스트 0줄) | PR 검수 대기 |
| 2026-12-23 | ⑫ v0.8.1 가드 3건(`versionCode 11`/`0.8.1`, `fix/v081-upload-guards`, `main` `9cff71b` 기준) — `CommandGuardPolicy`(일반 45초·업로드 95초·`expiresAt` 상한)+poller 취소(`CommandRunner.cancel`)·`validateUploadCommandArgs` 강화(혼합 MIME·제어문자·키 화이트리스트·`size`·timeout 불일치 400)·`AI/CHECKLIST-upload.md`(`FileProvider` 대안 메모) — Worker **106/106**·앱 **506개**·`lintDebug` 0 errors·권한 7종 유지·`worker/src/store.ts` 0줄 | PR 검수 대기 |
| 2026-12-24 | ⑬ v0.8.4 (`versionCode 14`/`0.8.4`, `fix/v084-fgs-timeout-poll-cap`, `main` `3634588` 기준) — 0.75초 폴링 상한(`PollCapGuard`: 연속 빈 응답 8회·누적 60초 → 3초 이상, 조용 60초 후 burst 복귀) · `onTimeout` 토렌트 일시정지→정리→사용자 알림(`remote_web_timeout`, 민감값 없음)→`stopSelf(startId)` · `CancelSlot` 경합 보강(`CancelSlotRegistry`·정확히 1회) · 체크리스트 `미확인` 2항목+기록표 행 — 앱 **568/568**·`lintDebug` 0 errors(8 warnings)·`assembleDebug` 35,388,201 bytes·권한 7종 유지·`AndroidManifest.xml`/`worker/`/`contracts/` 0줄 | PR 검수 대기 |
| 2026-12-25 | ⑭ v0.8.5 (`versionCode 15`/`0.8.5`, `feat/v085-sleep-wake-overlay`, `main` `e1b246f` 기준) — `ScreenWakePlan`(already_interactive·keyguard_secure·wakeup_requested, 최대 5초 wakeup WakeLock·`setShowWhenLocked`/`setTurnScreenOn`, 권한 추가 0) · `ScreenWakeWindow`(WeakReference) · `RemoteService`(wake/sleep/oled:true 안전 깨우기) · `MainActivity`(포그라운드 복귀 `BLACK_OVERLAY` 강제 복구) · `statusData` 선택 키 `screenInteractive`·`keyguardSecure`·`wakeResult` — 앱 **583/583**(+15)·`lintDebug` 0 errors(5 warnings)·`assembleDebug` 35,388,201 bytes·권한 7종 유지·`AndroidManifest.xml`/`worker/`/`contracts/` 0줄 · 실기기 `SCREEN_OFF` 확인 `미확인` | PR 검수 대기 |
| 2026-12-25 | ⑮ DO 1단계 (`feat/worker-do-relay-stage1`, `main` `0f39466` 기준, `worker/` 전용) — `CommandQueueDO`(SQLite DO, 내부 JSON op, 마이그레이션 v1~v3 `command_meta`) · `DOCommandBackend` 구현 · `factory` 옵트인 게이트(`COMMAND_BACKEND` 기본 kv · `RELAY_ID` · `DO_RELAY_ALLOWLIST`) · `index.ts` 백엔드 배선 + `/health` `backend`·`backendReason` · 빈 `/next` 폴링 행 쓰기 0회 · lease 45/95초·최대 3회 재배달 · `wrangler.toml` DO 바인딩 주석 가이드(기본 비활성, KV 즉시 롤백) — Worker **147/147**(기존 123 + 신규 24)·typecheck 통과 · `app/`·`tools/`·`.github/` 0줄 · 실배포 없음 | PR 검수 대기 |

## 4. 참고

- 사용자 선택(2026-12-16 10:29): 공기계 원격 실행 앱 중 **웹·VOD 전용 APK** 방식, 연결 통로는 **방법 A(Cloudflare Worker 중계)**.
- 까비 요청(2026-12-16): ① 단계에 **범용 릴레이 설정 구조**(누구나 자기 Worker URL·Bearer 토큰 입력, 토큰은 Keystore 암호화 저장·마스킹, 상태 화면에 설정됨/미설정)를 함께 넣는다.
- 대상 기기: 공기계 안드로이드폰, 한국 회선(집·매장 와이파이) 상시 연결.
- 주 사용 목적: 협회 보수교육 VOD 재생 확인, 이후 웹 기반 업무(체험단·설문·쇼핑 등) 자동화에도 같은 API를 재사용할 수 있음.
