# 까비 리모트 웹 — 원격 토렌트 다운로드 기능 통합 설계안

- 대상 저장소: `narcionv-dev/kkabi-remote-web`
- 기준 커밋: `ed0be16` (`main`, PR #7 `v0.4.1` 병합 상태, 2026-12-18 확인)
- 작성일: 2026-12-18
- 상태: **검수 완료 · 확정안** — PR A(프로토콜·정책·인터페이스)에서 이 문서를 `AI/DESIGN-torrent.md`로 포함해 구현 시작
- 검수: 까비(주민균 님 측 피클) — 통합 방향 확정(2026-12-18 06:27) · 설계 검수 통과 및 §14 결정 사항 6가지 확정(2026-12-18 06:54)

---

## 0. 한눈에 보기

| 항목 | 제안 |
| --- | --- |
| 엔진 | `org.libtorrent4j:libtorrent4j` + Android 네이티브 jar (1순위, `2.1.0-38`). 16KB 페이지 정렬이 문제가 되면 같은 libtorrent 코어의 FrostWire `jlibtorrent-android` AAR(`2.1.3.4`, API 26+, 16KB 호환 명시)로 교체 |
| APK 크기 | 현재 4.1MB → **arm64-v8a만 ≈ 21MB**, **arm64-v8a + armeabi-v7a ≈ 34MB** (네이티브 `.so` 무압축 저장 기준, 실측 jar 기준 계산). ABI 4종 포함 시 약 60MB+. 실제 값은 PR B 빌드에서 측정해 기록 |
| 추가 권한 | **0개**. 기존 7종(`INTERNET`, `ACCESS_NETWORK_STATE`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, `FOREGROUND_SERVICE_MEDIA_PLAYBACK`, `POST_NOTIFICATIONS`, `WAKE_LOCK`) 그대로. `MANAGE_EXTERNAL_STORAGE`·`WRITE_EXTERNAL_STORAGE`·`READ_EXTERNAL_STORAGE` **불필요** |
| 저장 경로 | 앱 전용 외부 저장소 `getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS)/torrents/` (스코프드 스토리지, 권한 0). 필요 시 완료 파일을 `MediaStore.Downloads`로 내보내는 기능은 선택(후속) |
| 백그라운드·슬립 | 기존 `RemoteService`(FGS `dataSync`, 재생 중에만 `mediaPlayback`) 수명주기에 `TorrentManager`를 귀속. **토렌트 전용 `PARTIAL_WAKE_LOCK`**(태그 `kkabiRemoteWeb:torrent`, 10분 타임아웃·활성 중 1초 tick에서 갱신)을 따로 두어 **활성 다운로드가 있을 때만 유지하고, 완료·일시정지·제거 시 즉시 해제**. `sleep`은 화면만 끄고(꺼짐 방지 OFF·밝기 원복) 다운로드는 계속 |
| 명령 확장 | 기존 11종 + **5종**: `torrent_add`, `torrent_status`, `torrent_pause`, `torrent_resume`, `torrent_remove`. Worker(`worker/src/commands.ts`)와 앱(`relay/RelayCommand.kt`)이 같은 규칙으로 이중 검증 |
| `state` 응답 | 기존 필드 유지 + `torrent: { active, total, progress, downloadRateBps, uploadRateBps, error }` 요약 추가 (파일 이름·마그넷·트래커 주소는 넣지 않음) |
| 안전장치 | 합법·공개 자료 전용(검색·색인·추천 기능 없음), 업로드(시딩) 기본 비활성·속도 상한, Wi-Fi 전용 기본, 동시 다운로드 3개·총 용량 8GB·최소 여유 공간 1GB, 경로 탈출 차단, 로그·결과·알림에 마그넷/트래커/패스키 미노출 |
| PR 분할 | **PR A**: Worker 명령 스키마 + 앱 명령 파싱·`TorrentEngine` 인터페이스·정책·단위 테스트(네이티브 의존 없음, APK 크기 변화 없음) → **PR B**: libtorrent4j 연동 + `TorrentManager`/`RemoteService` 통합 + 저장소·WakeLock·UI·CI·실측 크기 |

### 검수에서 확정된 결정 사항 (2026-12-18 06:54, 까비 회신 · 상세는 §14)

1. **네이티브 래퍼**: `libtorrent4j 2.1.0-38` 1순위 (PR B에서 `readelf -lW` 16KB 정렬 확인, 문제 시 `jlibtorrent 2.1.3.4`로 교체)
2. **ABI 구성**: `arm64-v8a` + `armeabi-v7a` (약 34MB) — 공기계가 모두 arm64로 확인되면 추후 축소 검토
3. **Android 15 `dataSync` 6시간 제한**: 옵션 A — 기존 `dataSync` 유지 + `onTimeout` 안전 일시정지(권한 추가 0)
4. **저장 위치**: 앱 전용 외부 저장소 `getExternalFilesDir(DIRECTORY_DOWNLOADS)/torrents/` (권한 0)
5. **기본 정책값**: 시딩 기본 끔·16 KiB/s 상한, Wi‑Fi 전용 기본 ON, 동시 3개·총 8GB·여유 1GB, 재시작 시 `interrupted` 수동 재개
6. **버전·문서**: PR B는 `v0.5.0`(`versionCode 6`), 이 문서를 PR A에 `AI/DESIGN-torrent.md`로 포함

---

## 1. 목표 및 범위

### 1.1 목표

한국 회선에 물린 공기계가 **화면이 꺼진 슬립 상태에서도** 원격 명령으로 합법적·공개 자료의 토렌트/마그넷을 받고, 진행 상황을 조회하며, 일시정지·재개·제거할 수 있게 `kkabi-remote-web`에 토렌트 다운로드 기능을 통합한다.

- 예시: 우분투·데비안 등 리눅스 ISO(공식 배포 토렌트/마그넷), 퍼블릭 도메인 자료, 오픈소스 데이터셋, Creative Commons 배포물
- 기존 릴레이 구조(Cloudflare Worker → 앱 3초/30초 폴링)를 그대로 쓴다. 기기 쪽 인바운드 포트·터널·외부 앱(Termux 등) 설치 없음
- 기존 기능(웹 열기·클릭·입력·재생·스크린샷·원격 전원 제어·화면 UX)과 권한 7종·토큰 보안 원칙은 그대로 유지

### 1.2 포함

- 토렌트 엔진 추상화(`TorrentEngine`)와 `libtorrent4j` 구현
- `RemoteService` 수명주기에 묶인 `TorrentManager`(세션·작업·저장소·WakeLock)
- Worker 명령 5종 추가 및 검증 규칙
- 앱 전용 외부 저장소에 스코프드 스토리지로 저장(권한 추가 없음)
- 슬립 상태 유지, 완료·일시정지 시 락 해제, Android 15 FGS 제한 대응
- 상태 표시(앱 상세 줄·알림 한 줄)와 `state` 응답 요약
- 단위 테스트·Worker 테스트·실기기 검수 항목

### 1.3 제외 (명시적 비목표)

- **저작권 침해 자료의 검색·추천·수집·대행 금지.** 토렌트 검색 엔진, 트래커 목록, 불법 사이트 연동, 마그넷 생성/추천 기능은 만들지 않는다. 사용자가 Bearer 토큰으로 직접 넘긴 마그넷/공식 `.torrent` 주소만 처리한다(README의 기존 원칙 “본인 계정의 실제 이용을 돕는 도구”와 같은 선)
- 다운로드한 파일을 앱에서 열거나 WebView로 보여 주지 않는다(파일 실행·`file://` 접근 없음)
- 다운로드 완료 파일을 공용 `Downloads/` 폴더에 자동 이동하는 기능(필요하면 PR C에서 `MediaStore.Downloads` 내보내기로 선택)
- 속도 제한 원격 명령, RSS/자동 구독, 예약 다운로드, 시딩 비율 관리
- iOS/데스크톱 등 다른 플랫폼

### 1.4 용어

- **작업(task)**: 사용자가 추가한 토렌트 1건. `id`는 정보 해시(infohash) 앞 12자리 소문자 16진수(`^[a-f0-9]{12}$`)
- **활성(active)**: 지금 실제로 피어와 조각을 주고받는 작업(`downloading`·`metadata`). `queued`·`paused`·`completed`·`error`는 활성 아님

---

## 2. 현재 구조 요약 (설계의 출발점)

| 영역 | 현재 구현 (`ed0be16`) |
| --- | --- |
| 앱 진입 | `ui/MainActivity.kt` — 배지+요약 2줄, 상세 줄(`detailsPanel`), 주소 줄, 동작 줄, 접는 설정 패널, 웹 영역 |
| 서비스 | `service/RemoteService.kt` — FGS `dataSync|mediaPlayback`, `PARTIAL_WAKE_LOCK`(10분 타임아웃, 1초 tick에서 재확보, `cleanup`/`onDestroy`에서 해제), `WifiLock`, `Handler` 1초 tick, `RelayPoller` |
| 명령 실행 | `relay/WebCommandRunner.kt` — 메인 스레드에서 실행, `DeviceControl`로 전원 명령 위임, 결과는 `CommandOutcome` → `ResultPayload.encode` → `POST /result` |
| 명령 정의 | `relay/RelayCommand.kt` — `CommandName` 11종(`open click type scroll eval state screenshot sleep wake standby resume`), 앱 쪽 2차 검증 `CommandParser.validate` |
| 상태 | `state/RemoteWebState.kt`(`RemoteSnapshot`), `state/RemotePowerPlan.kt`(`statusData`), `relay/StateProbe.kt`(`state` 응답 병합), `state/StatusText.kt`(알림·화면 문구) |
| 모드 | `state/RemoteMode.kt` — `ACTIVE` 3초 / `STANDBY` 30초 폴링. `sleep`·`standby`는 서비스를 끄지 않음 |
| FGS 타입 | `state/FgsTypePlan.kt` — 재생 중일 때만 `mediaPlayback`, 그 밖에는 `dataSync`(Android 15 하루 6시간 제한, `onTimeout`에서 정리 후 `stopSelf`) |
| Worker | `worker/src/commands.ts`(허용 목록·`validateArgs`·`parseResultInput`), `worker/src/index.ts`(`/cmd`·`/next`·`/result`·`/result/:id`·`/health`), `worker/src/store.ts`(KV 단일 키 `queue`, TTL 120초/600초, `list` 미사용) |
| 권한 | 7종(`INTERNET`, `ACCESS_NETWORK_STATE`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, `FOREGROUND_SERVICE_MEDIA_PLAYBACK`, `POST_NOTIFICATIONS`, `WAKE_LOCK`). 위험 권한 0건 |
| 빌드 | AGP 8.7.3 / Kotlin 2.0.21 / Gradle 8.9, `minSdk 26`, `targetSdk 35`, `versionCode 5` / `0.4.1`, debug APK 4,277,563 bytes |
| 테스트 | 앱 JVM 단위 테스트 227개, Worker `node --test` 34개, CI(`.github/workflows/ci.yml`)가 테스트·APK·`aapt2 dump permissions` 위험 권한 검사 |

설계는 이 구조의 관례를 그대로 따른다.

- Android 의존이 없는 판단·검증 로직은 순수 Kotlin(`state/` 또는 새 `torrent/`)으로 빼서 JVM 단위 테스트로 검증한다.
- 서비스는 `applicationContext`만 쓰고 Activity/Window 참조를 갖지 않는다.
- 락은 항상 타임아웃을 걸고, 정리 경로(`cleanup()`·`onDestroy()`)에서 반드시 해제한다.
- Worker와 앱이 같은 검증을 두 번 한다(Worker는 저장 전 400, 앱은 실행 전 `CommandParser.validate`).
- 토큰·비밀은 결과·알림·로그에 넣지 않는다.

---

## 3. 아키텍처 설계

```
[원격]  POST /cmd { cmd:"torrent_add", args:{ uri:"magnet:?xt=..." } }
   │
   ▼
[Cloudflare Worker]  commands.ts: ALLOWED_COMMANDS 16종, validateArgs
   │  KV queue (단일 키, TTL 120초, 큐 상한 32건)
   ▼
[공기계 앱 RemoteService]
   ├─ RelayPoller (3초/30초 폴링, 백오프)
   ├─ WebCommandRunner
   │     ├─ 웹 명령 7종 → WebView (기존 그대로)
   │     ├─ 전원 명령 4종 → DeviceControl (기존 그대로)
   │     └─ 토렌트 명령 5종 → TorrentControl ──┐
   ├─ RemoteWebState ← TorrentManager 요약(1초 캐시) │
   ├─ WakeLock(기존) + TorrentWakeLock(신규, 활성 중만) │
   └─ TorrentManager ◀──────────────────────────┘
         ├─ TorrentEngine (인터페이스)
         │     └─ LibtorrentEngine (SessionManager, 전용 핸들러 스레드)
         ├─ TorrentPolicy (순수 검증·상한·요약)
         ├─ TorrentStore (앱 내부 메타데이터, 원자적 쓰기)
         └─ 저장소: getExternalFilesDir(DIRECTORY_DOWNLOADS)/torrents/<taskId>/
```

### 3.1 신규·수정 파일

| 구분 | 파일 | 책임 |
| --- | --- | --- |
| 신규 | `app/src/main/java/com/kkabi/remoteweb/torrent/TorrentEngine.kt` | 순수 인터페이스 + 데이터 클래스(`TorrentTask`, `TorrentSnapshot`, `TorrentState`, `TorrentAddResult`, `TorrentFailure`). Android·libtorrent 타입 미노출 |
| 신규 | `app/src/main/java/com/kkabi/remoteweb/torrent/TorrentPolicy.kt` | 순수 정책: 소스 URI 검증, id/이름 정규화, 경로 탈출 차단, 동시 작업·용량·여유 공간 상한, Wi-Fi 전용 판단, 요약 문구, 민감 정보 마스킹 |
| 신규 | `app/src/main/java/com/kkabi/remoteweb/torrent/TorrentLimits.kt` | 상수 한 곳(`MAX_ACTIVE=3`, `MAX_TASKS=10`, `TOTAL_LIMIT_BYTES=8GiB`, `PER_TASK_MAX_BYTES=4GiB`, `MIN_FREE_BYTES=1GiB`, `UPLOAD_LIMIT_BPS=16KiB/s`, `MAX_TORRENT_FILE_BYTES=2MiB` 등) |
| 신규 | `app/src/main/java/com/kkabi/remoteweb/torrent/LibtorrentEngine.kt` | `libtorrent4j` 구현체. `SessionManager` 소유, 단일 `HandlerThread("torrent-engine")`, alert 처리, `stop()`에서 세션 정지·리스너 해제 |
| 신규 | `app/src/main/java/com/kkabi/remoteweb/torrent/TorrentManager.kt` | 서비스 수명주기 객체. 명령 처리, 최신 스냅샷 캐시(1초), 활성 수 변화 시 WakeLock 콜백, 저장·복구, 정리 |
| 신규 | `app/src/main/java/com/kkabi/remoteweb/torrent/TorrentStore.kt` | `filesDir/torrents/tasks.json`(원자적 temp+rename), 세션/리줌 데이터 경로 헬퍼. 민감 정보 정제 저장 |
| 신규 | `app/src/main/java/com/kkabi/remoteweb/relay/TorrentControl.kt` | `DeviceControl`과 같은 창구 인터페이스. `WebCommandRunner`가 libtorrent를 직접 모르게 함. 테스트용 `FakeTorrentControl` |
| 수정 | `relay/RelayCommand.kt` | `CommandName`에 5종 추가, 인자 접근자(`torrentUri`, `torrentId`, `deleteFiles`), `CommandParser.validate`에 토렌트 규칙 추가 |
| 수정 | `relay/WebCommandRunner.kt` | 생성자에 `torrentControl: TorrentControl?` 추가, 토렌트 명령 5종 비동기 디스패치(각 15초 타임아웃, `OnceCallback` 재사용) |
| 수정 | `service/RemoteService.kt` | `TorrentManager` 생성·정리, `TorrentControl` 구현, 토렌트 전용 WakeLock(활성 시 획득·갱신, 비활성 시 해제), `onTimeout`에서 안전 일시정지, 알림 요약 전달 |
| 수정 | `state/RemoteWebState.kt`, `state/StatusText.kt`, `state/RemotePowerPlan.kt`, `relay/StateProbe.kt` | `RemoteSnapshot`에 `torrentSummary: TorrentSummary?`(또는 문구), `state` 응답에 `torrent` 요약 병합, 알림 한 줄(파일 이름 없음) |
| 수정 | `relay/DeviceControl.kt` | `status()` 반환에 토렌트 요약을 합칠 수 있게 서비스 쪽에서 주입(또는 `StateProbe.merge`에 별도 인자) |
| 수정 | `ui/MainActivity.kt`, `res/layout/activity_main.xml`, `res/values/strings*.xml` | 상세 줄에 `토렌트:` 한 줄 + 설정 패널에 “Wi‑Fi에서만 받기” 체크박스(선택). 기존 줄·동작·접기 유지 |
| 수정 | `app/build.gradle.kts`, `app/proguard-rules.pro` | 네이티브 의존성, `ndk { abiFilters }`, keep 규칙(`-keep class org.libtorrent4j.swig.libtorrent_jni { *; }`) |
| 수정 | `.github/workflows/ci.yml` | APK 크기 기록, 금지 권한 검사에 `MANAGE_EXTERNAL_STORAGE|WRITE_EXTERNAL_STORAGE|READ_EXTERNAL_STORAGE` 추가(권한 최소화 회귀 방지), ABI 분리 시 산출물 이름 처리 |
| 수정 | `worker/src/commands.ts`, `worker/src/store.ts`, `worker/test/worker.test.ts`, `worker/README.md` | 명령 5종·검증·큐 상한·테스트·문서 |
| 수정 | `README.md`, `AI/TASKS.md`, `AI/CHANGELOG.md` | 사용법·명령 표(16종)·권한·크기·검증 기록 |

---

## 4. 엔진 선택 및 APK 크기 영향

### 4.1 후보 비교

| 후보 | 크기·의존 | 장점 | 단점·리스크 | 판정 |
| --- | --- | --- | --- | --- |
| **`libtorrent4j` (aldenml)** | Java 래퍼 jar **0.83MB** + ABI별 네이티브 jar(arm64 jar 6.25MB, 내부 `libtorrent4j.so` 무압축 **15.87MB**). Maven Central. MIT | 성숙한 libtorrent 코어(마그넷·DHT·PEX·uTP·BEP 52 v2·암호화·Fast resume). Maven Central만으로 빌드 가능. Kotlin/Java에서 바로 사용 | 2.1.0-39(2026-02)부터 **minSdk 28** 요구 → 현재 앱 `minSdk 26`과 충돌하므로 `2.1.0-38`(2025-09, API 26 지원) 사용. 16KB 페이지 정렬 여부는 빌드 검증 필요. jar 안의 `.so` 패키징(AGP 레거시 처리) 확인 필요 | **1순위** |
| **FrostWire `jlibtorrent`** | AAR 63.1MB(4 ABI 전부) / arm64 jar 5.95MB, arm jar 5.13MB. 저장소 `https://dl.frostwire.com/maven` | 같은 libtorrent 코어. 2.1.3.4(2026-12-16) 최신. **Android API 26+·16KB 페이지 크기 호환 명시**, R8 keep 규칙 내장 AAR. 자체 `SessionManager` API가 단순 | Maven Central이 아닌 별도 저장소 추가(`settings.gradle.kts`의 `dependencyResolutionManagement`). API가 `com.frostwire.jlibtorrent.*`라 코드·keep 규칙 차이 | **2순위(교체 가능)** — `TorrentEngine` 뒤에 숨겨 래퍼 교체 비용을 작게 |
| 순수 Java 경량 라이브러리(ttorrent 등) | 수백 KB, 네이티브 없음 | APK 증가 거의 없음 | 마그넷 메타데이터 획득·DHT·PEX·uTP·암호화·v2 토렌트 미지원/미흡, 유지보수 정체. 공개 ISO의 마그넷 배포를 감당하지 못함 | 부적합 |
| 외부 앱(LibreTorrent/Flud) 인텐트 연동 | 0MB | 앱 가볍다 | 원격 명령으로 상태 조회·제어·저장 경로 통제 불가. 사용자가 이미 “앱 안에 넣어 달라”고 결정 | 범위 밖 |
| aria2/transmission 바이너리 동봉·실행 | 수 MB | CLI | Android 10+ 앱 쓰기 가능한 홈 디렉터리 실행 금지(W^X), 셸 필요, 보안·유지보수 부담 | 부적합 |

### 4.2 실측 크기 (2026-12-18, Maven Central `2.1.0-38` 직접 내려받아 확인)

| 구성 요소 | jar 크기 | 내부 네이티브 `.so` (무압축 / jar 내 압축) |
| --- | ---: | ---: |
| `libtorrent4j` (Java·SWIG 클래스 576개) | 0.83MB | — |
| `libtorrent4j-android-arm64` | 6.25MB | `lib/arm64-v8a/libtorrent4j.so` **15.87MB** / 5.96MB |
| `libtorrent4j-android-arm` | 5.43MB | `lib/armeabi-v7a/libtorrent4j.so` **13.22MB** / 5.18MB |
| `libtorrent4j-android-x86_64` | 6.09MB | `lib/x86_64/libtorrent4j.so` **16.39MB** / 5.81MB |
| `libtorrent4j-android-x86` | (미측정, 약 13MB 수준) | — |

AGP 8.7의 기본 패키징(`useLegacyPackaging = false`, `minSdk ≥ 23`)은 `.so`를 **압축하지 않고 16KB 정렬로 APK에 저장**한다. 따라서 APK 증가분은 jar 크기가 아니라 **무압축 `.so` 크기 + Java 래퍼 0.8MB**로 계산해야 한다.

| ABI 구성 | 예상 APK (debug, 무압축 기준) | 비고 |
| --- | ---: | --- |
| 현재 (`0.4.1`) | 4.1MB (4,277,563B) | — |
| **arm64-v8a 단독** | **≈ 21MB** (4.1 + 15.9 + 0.8 + 여유) | 최신 안드로이드폰 공기계라면 충분. 가장 가볍다 |
| **arm64-v8a + armeabi-v7a** | **≈ 34MB** (4.1 + 29.1 + 0.8 + 여유) | 구형 32비트 공기계까지 안전. 단일 APK |
| 4 ABI 전부(필터 없음) | ≈ 60MB+ | x86 계열은 불필요. 넣지 않는다 |
| 참고: `useLegacyPackaging = true`(압축 저장) | arm64 ≈ 11MB / 두 ABI ≈ 16MB | APK는 작아지지만 설치 시 압축 해제·실행 속도 저하, 설치 후 점유는 동일. 권장하지 않음 |
| 참고 실측 사례 | LibreTorrent 4.0(libtorrent4j 2.1.0-37 사용) arm64 APK 22.4MB / arm 19.7MB / all 68.9MB | 우리 계산과 같은 경향 |

- **확정(2026-12-18)**: 공기계 ABI를 먼저 확인한다(`adb shell getprop ro.product.cpu.abi` 또는 앱 `Build.SUPPORTED_ABIS`를 상태 화면에 1회 표시). 확인 전 기본값은 **arm64-v8a + armeabi-v7a 단일 APK(약 34MB)**, 확인 후 arm64라면 PR B에서 `abiFilters += "arm64-v8a"`로 줄여 약 21MB로 빌드한다. 두 ABI 동봉은 “설치했는데 실행 안 됨(ABI 불일치)” 위험을 없앤다.
- **실측 필수**: PR B CI에서 `assembleDebug` 후 APK 바이트·`aapt2 dump badging`/`.so` 목록을 `AI/CHANGELOG.md`에 기록한다(위 수치는 jar 실측 기반 예상치).
- **16KB 페이지 크기**: Android 15+(일부 기기)에서 16KB 페이지 커널이 확산 중이다. `libtorrent4j 2.1.0-38`의 `arm64-v8a` `.so` LOAD 정렬(`0x4000` 이상)을 PR B에서 `readelf -lW`로 확인하고, 4KB면 FrostWire `jlibtorrent-android 2.1.3.4`(16KB 호환 명시·API 26+)로 교체한다. 인터페이스가 같아 `LibtorrentEngine` 구현만 바꾸면 된다.
- **minSdk**: `2.1.0-38`까지 API 26을 지원하므로 `minSdk 26`을 올리지 않는다. `2.1.0-39` 이상은 API 28 요구라 쓰지 않는다.
- **빌드 환경**: 네이티브는 미리 빌드된 jar로 배포되므로 CI에 NDK가 필요 없다(빌드 시간·러너 부담 없음). ProGuard는 현재 `isMinifyEnabled = false`지만 향후를 대비해 `-keep class org.libtorrent4j.swig.libtorrent_jni { *; }`를 `proguard-rules.pro`에 넣는다.
- **라이선스**: libtorrent4j MIT, libtorrent BSD. 앱 라이선스 표기·README에 출처를 적는다.

### 4.3 Gradle 변경 예시 (PR B)

```kotlin
// app/build.gradle.kts (발췌)
android {
    defaultConfig {
        ndk {
            // 공기계 ABI 확인 전 기본값. 확인 후 arm64-v8a만으로 줄일 수 있다.
            abiFilters += listOf("arm64-v8a", "armeabi-v7a")
        }
    }
    packaging {
        jniLibs {
            // 기본값(false) 유지 — .so를 무압축 16KB 정렬로 저장한다.
            useLegacyPackaging = false
        }
    }
}

dependencies {
    implementation("org.libtorrent4j:libtorrent4j:2.1.0-38")
    implementation("org.libtorrent4j:libtorrent4j-android-arm64:2.1.0-38")
    implementation("org.libtorrent4j:libtorrent4j-android-arm:2.1.0-38")
    // arm64 단독으로 결정되면 arm jar 한 줄 제거
}
```

- Gradle splits(ABI별 APK 분리)는 까비가 한 파일만 전달하는 현재 운영 규칙을 복잡하게 하므로 기본은 단일 APK + `abiFilters`만 사용한다. CI 아티팩트 이름(`kkabi-remote-web-v{versionName}-debug.apk`)은 그대로 유지된다.
- `libtorrent4j` jar 내부 `lib/<abi>/*.so`가 AGP 8.7에서 정상 패키징되는지 PR B 첫 빌드에서 `unzip -l app-debug.apk | grep libtorrent4j`로 확인한다. (AGP가 jar 안 `.so`를 자동 추출하지 않으면 `jniLibs.srcDirs`로 jar를 풀어 넣는 대신, FrostWire AAR 또는 `tasks` 추출 단계를 쓰는 대안을 그때 정한다.)

---

## 5. 필요 권한 최소화 및 저장 경로

### 5.1 권한: 추가 0건

| 권한 | 상태 | 토렌트 기능에서의 용도 |
| --- | --- | --- |
| `INTERNET` | 기존 | 피어·트래커·DHT 통신, `.torrent` HTTPS 다운로드 |
| `ACCESS_NETWORK_STATE` | 기존 | **Wi‑Fi 전용 기본 정책** 판정(`ConnectivityManager`·`NetworkCapabilities.NET_CAPABILITY_NOT_METERED`) |
| `FOREGROUND_SERVICE` / `FOREGROUND_SERVICE_DATA_SYNC` | 기존 | 서비스가 이미 `dataSync`로 선언됨. 토렌트도 이 타입 아래에서 돈다 |
| `FOREGROUND_SERVICE_MEDIA_PLAYBACK` | 기존 | VOD 재생 중에만(변경 없음). 토렌트 때문에 `mediaPlayback`을 쓰지 않는다 |
| `POST_NOTIFICATIONS` | 기존 | 상주 알림·토렌트 요약 |
| `WAKE_LOCK` | 기존 | 토렌트 전용 `PARTIAL_WAKE_LOCK` 포함 |

**추가하지 않는 권한(중요)**

- `MANAGE_EXTERNAL_STORAGE` — 없음. 공용 저장소 전체 접근이 필요 없다
- `WRITE_EXTERNAL_STORAGE` / `READ_EXTERNAL_STORAGE` — 없음. 아래 앱 전용 외부 저장소는 API 19+부터 권한 없이 접근 가능하다
- `ACCESS_FINE_LOCATION` / `NEARBY_WIFI_DEVICES` — 없음(Wi‑Fi 판정은 `ACCESS_NETWORK_STATE`의 능력 플래그로 충분)
- `REQUEST_INSTALL_PACKAGES` — 없음(받은 파일을 설치·실행하지 않음)
- `FOREGROUND_SERVICE_SPECIAL_USE` — **기본안에서는 추가하지 않음.** Android 15 `dataSync` 6시간 제한 대응은 §6.4 참고(까비 결정 사항)

### 5.2 저장 경로 (스코프드 스토리지)

```
context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS)   // /storage/emulated/0/Android/data/com.kkabi.remoteweb/files/Download
└─ torrents/
   ├─ <taskId>/                      // 작업별 하위 폴더 (경로 탈출 2차 방어)
   │   ├─ ubuntu-24.04.2-desktop-amd64.iso
   │   └─ ...
   └─ (완료·제거 시 정리)
```

- 앱 전용 외부 저장소는 **권한 0**으로 API 26~35 모두 동작하고, 앱 삭제 시 함께 정리된다. USB/`adb pull`로 꺼낼 수 있고, 내부 저장소(`filesDir`)보다 용량이 넉넉하다.
- 공용 `Downloads/`에 바로 받으려면 `MediaStore.Downloads`(API 29+)가 필요하지만, libtorrent는 POSIX 파일 경로에 직접 쓰므로 ContentResolver URI 스트림과 맞지 않는다. 그래서 **직접 다운로드는 앱 전용 폴더**, 사용자가 원하면 **완료 후 `MediaStore.Downloads`로 복사(내보내기)하는 선택 기능**을 PR C 후보로 둔다.
- `getExternalFilesDir`이 `null`이면(외부 저장소 미탑재·마운트 해제) `filesDir/torrents/`로 폴백하고 `torrent_status`에 `storage: "internal"`로 알린다.
- 캐시/임시: libtorrent 세션 상태·리줌 데이터는 `filesDir/torrents/session/`(앱 내부, 다른 앱 접근 불가).

### 5.3 경로 탈출·파일 이름 안전

- `save_path`는 항상 `<root>/<taskId>` 하나만 넘긴다(사용자 입력 경로 없음). 명령의 `name` 인자는 **표시용**일 뿐 경로로 쓰지 않는다.
- 토렌트 메타데이터가 도착하면(`metadata_received`) `TorrentInfo.fileStorage()`의 모든 파일 경로를 검사한다: `..` 포함, `/`·`\`로 시작, NUL·제어문자, Windows 예약어, 빈 이름이 있으면 그 작업을 `error`로 표시하고 파일 생성을 막는다. libtorrent 2.1.0-36+의 Android 파일 이름 검증과 별개로 앱에서 한 번 더 본다.
- 작업 완료·제거 시 `File(canonicalPath)`이 `<root>`의 `canonicalPath + File.separator`로 시작하는지 확인한 뒤에만 `delete()`한다(심볼릭 링크 추적 금지, `Files.isSymbolicLink` 확인).
- `torrent_remove`의 `deleteFiles` 기본값은 **false**(파일 보존). `true`일 때만 위 검증을 거쳐 작업 폴더를 지운다.

### 5.4 저장 공간·용량 상한 (`TorrentLimits`)

| 상수 | 값 | 동작 |
| --- | --- | --- |
| `MAX_TASKS` | 10 | 전체 작업 수(완료·일시정지 포함). 초과 시 `torrent_add` 거부 |
| `MAX_ACTIVE_TASKS` | 3 | 동시에 활성인 작업 수. 초과 시 `torrent_add` 거부(“동시 다운로드 3개까지 — 하나를 일시정지·제거 후 추가”) |
| `TOTAL_LIMIT_BYTES` | 8GiB | 앱 저장소 내 토렌트 총 크기(진행+완료) 상한. 추정치 초과 시 거부 |
| `PER_TASK_MAX_BYTES` | 4GiB | 메타데이터 도착 시 토렌트 총 크기가 이보다 크면 일시정지+오류 |
| `MIN_FREE_BYTES` | 1GiB | 저장소 여유 공간(`StatFs.availableBytes`)이 이보다 적으면 추가 거부·활성 작업 자동 일시정지(`no_space`) |
| `FREE_SPACE_MARGIN` | 1.10 | 메타데이터 크기 × 1.10 + 현재 예약분 ≤ 여유 공간 확인 |
| `MAX_TORRENT_FILE_BYTES` | 2MiB | HTTPS `.torrent` 파일 다운로드 크기 상한 |
| `MAX_URI_LENGTH` | 마그넷 4096 / URL 2048 | Worker·앱 공통 |

여유 공간 부족은 정지 조건으로 삼아 작업을 `paused`로 바꾸고 `error: "저장소 여유 공간 부족"`을 `torrent_status`에 남긴다. 공간이 회복돼도 자동 재개하지 않고 사용자의 `torrent_resume`을 기다린다.

---

## 6. 백그라운드·슬립 동작 방식

### 6.1 서비스 수명주기에 귀속

- `TorrentManager`는 `RemoteService`의 필드다. `onCreate`에서 `TorrentStore`·`LibtorrentEngine`을 준비(또는 첫 `torrent_*` 명령·서비스 시작 시 지연 생성)하고, 서비스 `cleanup()`과 `onDestroy()`에서 **한 번만** `stop()`을 부른다(`ServiceLifecycle`의 기존 단일 정리 패턴 재사용).
- `TorrentManager`·`LibtorrentEngine`은 `applicationContext`만 사용하고 Activity·Window·WebView 참조를 갖지 않는다.
- `TorrentManager`는 전용 `HandlerThread("torrent-engine")` 하나에서 libtorrent 호출을 순차 실행한다(대부분의 libtorrent4j 호출은 블로킹). 결과는 메인 `Handler`로 되돌려 `OnceCallback`(재사용)으로 한 번만 응답한다.
- 웹 명령과 토렌트 명령은 `RelayPoller`가 한 번에 하나씩 순차 실행한다(기존 구조). `torrent_add` 응답은 “추가 접수 + 작업 id”까지 즉시(≤ 수 초, `.torrent` URL 다운로드 포함 최대 15초) 돌려주고, 실제 진행은 `torrent_status`로 조회한다.

### 6.2 상태별 동작 표

| 상태 | 폴링 | 화면 | 서비스/WebView | 토렌트 | 락 |
| --- | --- | --- | --- | --- | --- |
| 활성(`ACTIVE`) | 3초 | 꺼짐 방지 ON(기본) | 유지 | 활성 작업 계속 | 기존 WakeLock + 토렌트 WakeLock(활성 시) |
| `sleep`(기본 `standby:true`) | 30초 | **꺼짐 방지 OFF·밝기 원복 → 기기 절전으로 화면 꺼짐** | 유지(`wake` 수신) | **계속 다운로드**(활성 작업 있으면 토렌트 WakeLock 유지) | 기존 WakeLock + 토렌트 WakeLock(활성 시) + WifiLock |
| `standby` | 30초 | 화면 설정 유지 | 유지 | 계속 | 동일 |
| 토렌트 작업 없음(완료·전부 일시정지·제거) | 모드에 따름 | 모드에 따름 | 유지 | 없음 | **토렌트 WakeLock 즉시 해제** |
| Android 15 `onTimeout`(dataSync 6h) | 중지 | 원복 | 정리·`stopSelf` | **안전 일시정지 + 리줌 저장** | 전부 해제 |
| 알림 `중지`(`ACTION_STOP`) | 없음 | 원복 | `cleanup()` | 일시정지 + 리줌 저장 후 세션 정지 | 전부 해제 |

### 6.3 WakeLock 정책

기존 `RemoteService`의 `wakeLock`(태그 `kkabiRemoteWeb:playback`, `acquire(10분)`, 1초 tick에서 재확보)은 폴링·VOD 재생을 위해 **그대로 둔다**(기존 동작 회귀 방지). 토렌트를 위해 **전용 락을 추가**한다.

```kotlin
// RemoteService 내 (개념)
private const val TORRENT_WAKE_LOCK_TAG = "kkabiRemoteWeb:torrent"
private const val TORRENT_WAKE_LOCK_TIMEOUT_MILLIS = 10 * 60 * 1000L

// TorrentManager가 활성 수 변화(0 → 1, 1 → 0)를 콜백으로 알린다.
private fun onTorrentActiveChanged(active: Boolean) {
    if (active) ensureTorrentWakeLock() else releaseTorrentWakeLock()
}

// 1초 tick: 활성 다운로드가 있고 락이 타임아웃으로 풀렸으면 다시 잡는다.
private fun ensureTorrentWakeLock() {
    val lock = torrentWakeLock ?: return
    if (!lock.isHeld) runCatching { lock.acquire(TORRENT_WAKE_LOCK_TIMEOUT_MILLIS) }
}
```

- **획득 조건**: `TorrentManager`의 활성 작업 수(지금 데이터를 주고받는 `metadata`·`downloading`) > 0. `queued`·`paused`·`completed`·`error`는 활성 아님.
- **갱신**: 활성인 동안 1초 tick(`tick` Runnable)에서 타임아웃으로 풀렸으면 재획득. 잡은 채 잊히는 락이 없도록 매번 타임아웃을 건다(기존 규칙과 동일).
- **해제**: 마지막 활성 작업이 완료·일시정지·제거되어 활성 수가 0이 되는 순간 `release()`; `cleanup()`·`onDestroy()`·`onTimeout`에서도 반드시 `release()` 후 `torrentWakeLock = null`.
- **`sleep`과의 조화**: `sleep`은 `ScreenAwakeStore.keepScreenOn = false`와 밝기 원복만 하고 `applySleep()`에서 토렌트를 건드리지 않는다. 화면은 기기 자동 꺼짐으로 꺼지지만 `PARTIAL_WAKE_LOCK`(CPU) + `WifiLock`(무선) + FGS가 유지되어 다운로드가 이어진다. `sleep` 뒤에도 `wake` 수신은 기존처럼 30초 폴링으로 가능하다. 다운로드까지 멈추고 싶으면 `torrent_pause`를 함께 보낸다.
- **완료 시**: 마지막 작업이 완료되면 토렌트 락을 즉시 해제한다. 기존 서비스 WakeLock은 폴링용으로 남는다(기존 `sleep` 대기 동작과 동일).
- **WifiLock**: 기존 `WIFI_MODE_FULL_LOW_LATENCY`(Q+)를 그대로 쓴다. 활성 다운로드 중에는 Wi‑Fi 라디오가 유지된다.

### 6.4 Foreground Service 타입과 Android 15 `dataSync` 6시간 제한

- 토렌트 다운로드는 기존 `dataSync` FGS 아래에서 돈다(권한 추가 0). **`mediaPlayback`으로 올리지 않는다** — 재생하지 않는데 미디어 타입을 선언하지 않는다는 `FgsTypePlan` 원칙 유지.
- Android 15(API 35)는 `dataSync` Foreground Service에 하루 6시간 제한이 있고, 초과하면 `RemoteService.onTimeout(startId, fgsType)`이 불린다. 현재는 `stopAndCleanup()`으로 전부 정리한다. 토렌트가 있으면 `onTimeout`에서 **`TorrentManager.pauseAllForTimeout()`(메타데이터·리줌 저장 + 모든 작업 일시정지)** 을 먼저 하고, 저장소·락 정리 후 `stopSelf`한다. 상태 문구는 “시스템 제한으로 중지됨(Android 15 dataSync 6시간) — 다시 시작해 주세요”를 유지한다. 서비스가 다시 시작되면 작업 목록은 남아 있고 `paused`/`interrupted` 상태로 보이며, `torrent_resume`으로 이어 받는다.
- 6시간 제한이 실제로 불편하면(대용량 데이터셋 등) 선택지:
  - **A(기본 권장)**: `dataSync` 유지, 6시간 도달 시 안전 일시정지. 공개 ISO(1~5GB)는 가정용 회선에서 보통 6시간 안에 끝난다.
  - **B(까비 승인 시)**: `FOREGROUND_SERVICE_SPECIAL_USE`(일반 권한, 런타임 팝업 없음) + `<service>`에 `foregroundServiceType="specialUse"`와 `<property android:name="android.app.PROPERTY_SPECIAL_USE_FGS_SUBTYPE" android:value="remote_torrent_download"/>`를 추가해 시간 제한 없는 타입으로 올린다. **권한이 1종 늘고**(앱 매니페스트·CI 권한 목록 변경), “특수 용도” 선언이 정직한지 검수 필요. PR B에서는 A로 두고, 필요하면 PR C에서 별도 합의 후 전환한다.

### 6.5 네트워크·배터리 보호

- **Wi‑Fi 전용 기본(`wifiOnly = true`)**: `ConnectivityManager.getNetworkCapabilities(activeNetwork)`의 `NET_CAPABILITY_NOT_METERED` 확인. 모바일 데이터·종량제 테더링에서는 `torrent_add`를 거부(“Wi‑Fi 연결에서만 받도록 설정돼 있습니다”)하고, 다운로드 중 Wi‑Fi가 끊기면 자동 일시정지(`error: "Wi‑Fi 끊김으로 일시정지"`) 후 Wi‑Fi 복귀 시 **자동으로 일시정지된 작업만** 재개한다(사용자가 직접 일시정지한 작업은 그대로). 필요한 권한은 기존 `ACCESS_NETWORK_STATE`뿐.
- **업로드(시딩) 보호**: 기본 업로드 비활성. 구현은 (1) 세션 전역 업로드 속도 상한 `UPLOAD_LIMIT_BPS = 16 KiB/s`(피어 교환 최소치) (2) 작업이 `finished`/`seeding` 상태가 되면 자동 일시정지(자동 시딩 안 함). `torrent_status`의 `uploadRateBps`로 확인 가능. 시딩을 원하면 후속 설정에서 허용하되 기본값은 끄기.
- **라우터 포트 개방 없음**: UPnP·NAT‑PMP·LSD 비활성(`enable_upnp=false`, `enable_natpmp=false`, `enable_lsd=false`), 인바운드 리슨 포트는 랜덤·최소화. 공개 토렌트는 아웃바운드·DHT로 충분하다(집·매장 공유기의 포트가 열리지 않게).
- **배터리**: FGS + WakeLock + Wi‑Fi 유지로 슬립 중에도 받는다. 기기 절전(Doze) 예외가 없으면 제조사가 백그라운드 네트워크를 제한할 수 있으므로, 기존 보수교육 운영처럼 공기계에서 “배터리 최적화 제외”를 한 번 설정해 두는 것을 안내한다(새 권한 요청 아님).
- **알림**: 상주 알림 본문은 기존 형식(재생·모드·폴링 한 줄)에 활성 토렌트가 있을 때만 한 줄을 덧붙인다: `토렌트 1개 · 42% · 1.2 MB/s`. **파일 이름·마그넷·주소·트래커는 넣지 않는다**(잠금화면 노출 방지).

---

## 7. Worker·앱 원격 명령 프로토콜 확장

### 7.1 추가 명령 5종 (기존 11종 → 16종)

| 명령 | 인자 | 앱 동작 | 결과 `data` |
| --- | --- | --- | --- |
| `torrent_add` | `uri`(마그넷 또는 `https://… .torrent`), `name?`(표시용, 최대 120자) | 형식·용량·동시 활성 수·여유 공간·Wi‑Fi 확인 → 작업 추가. 마그넷은 메타데이터 획득 대기(`metadata`), `.torrent`는 HTTPS로 받아(≤2MiB) 파싱 후 시작 | `{ id, duplicate, state, name?, queued:false }` |
| `torrent_status` | `id?`(선택) | 캐시된 최신 스냅샷 반환(1초 주기 갱신). `id`가 있으면 해당 작업 상세만 추가 | 아래 §7.3 요약 + `tasks[]` |
| `torrent_pause` | `id` | 해당 작업 일시정지(리줌 데이터 저장). 마지막 활성이면 토렌트 WakeLock 해제 | `{ id, state:"paused", ...요약 }` |
| `torrent_resume` | `id` | 해당 작업 재개(공간·Wi‑Fi·활성 수 재확인) | `{ id, state, ...요약 }` |
| `torrent_remove` | `id`, `deleteFiles?`(기본 `false`) | 작업 제거(기본 파일 보존). `deleteFiles:true`면 경로 검증 후 폴더 삭제 | `{ id, removed:true, deletedFiles:boolean, ...요약 }` |

- 기존 명령(`open` 등 11종)은 이름·인자·동작·결과가 **하나도 바뀌지 않는다**. `state` 응답에 요약 필드만 추가된다(기존 소비 코드는 모르는 키를 무시하므로 호환).
- `sleep`·`standby`·`wake`·`resume`의 의미도 그대로다. `sleep`은 토렌트를 멈추지 않는다(§6.3).

### 7.2 파라미터 검증 (Worker `validateArgs` ↔ 앱 `CommandParser.validate` 동일 규칙)

| 항목 | Worker 상수·규칙 | 앱 검증 |
| --- | --- | --- |
| `torrent_add.uri` — 마그넷 | 문자열, 길이 4096 이하, 공백·제어문자 불가, `/^magnet:\?/i`로 시작하고 `xt=urn:btih:<40 hex 또는 32 base32>` 또는 `xt=urn:btmh:1220<64 hex>` 포함 | 동일 + `TorrentPolicy.parseSource()`가 최종 해석 |
| `torrent_add.uri` — `.torrent` URL | 문자열, 길이 2048 이하, `https://`만, `new URL()` 파싱 성공, `username`/`password` 없음, 경로(쿼리 제외)가 `.torrent`로 끝남(대소문자 무시), 호스트 비어 있지 않음 | 동일. `http://` 거부(앱의 HTTPS 전용 원칙) |
| `torrent_add.name` | 선택. 문자열, 트리밍 후 1~120자, 제어문자 제거(앱에서 표시용으로만 사용) | 동일 |
| `id` (`torrent_status` 제외 3종) | 필수, `^[a-f0-9]{12}$` | 동일 |
| `torrent_remove.deleteFiles` | 선택, boolean | 동일 |
| `torrent_status.id` | 선택, 있으면 `^[a-f0-9]{12}$` | 동일 |
| 큐 상한 | 대기 명령 32건 초과 시 `POST /cmd`를 `429`(“명령 큐가 가득 찼습니다”)로 거부 (`store.ts`에서 `loadQueue` 결과로 판정) | — |

- 검증 실패는 기존과 같이 Worker가 `400`으로 거부하고 큐에 넣지 않는다. 앱 쪽 검증 실패는 그 명령 id의 실패 결과(`ok:false, error`)로 돌아간다.
- **작업 상한은 앱이 판정**한다(Worker는 앱의 활성 수·여유 공간을 모른다). 초과 시 `torrent_add` 결과가 `ok:false, error:"동시 다운로드 3개까지…"`가 되고 새 작업은 만들지 않는다.
- **중복 추가**: 같은 정보 해시 작업이 이미 있으면 새로 만들지 않고 기존 `id`와 `duplicate:true`를 돌려준다(마그넷은 `xt`의 해시, `.torrent`는 파싱한 해시).

### 7.3 `torrent_status` 응답 예시

```json
{
  "ok": true,
  "cmd": "torrent_status",
  "data": {
    "active": 1,
    "paused": 1,
    "completed": 0,
    "error": 0,
    "total": 2,
    "progress": 0.42,
    "downloadRateBps": 1240000,
    "uploadRateBps": 0,
    "wifiOnly": true,
    "wifiConnected": true,
    "freeSpaceBytes": 18253611008,
    "storageLimitBytes": 8589934592,
    "tasks": [
      {
        "id": "a1b2c3d4e5f6",
        "name": "ubuntu-24.04.2-desktop-amd64.iso",
        "state": "downloading",
        "progress": 0.42,
        "downloadRateBps": 1240000,
        "uploadRateBps": 0,
        "totalBytes": 6165626880,
        "downloadedBytes": 2589563289,
        "paused": false,
        "error": null
      },
      {
        "id": "0f1e2d3c4b5a",
        "name": "debian-12.9.0-amd64-netinst.iso",
        "state": "paused",
        "progress": 0.03,
        "downloadRateBps": 0,
        "uploadRateBps": 0,
        "totalBytes": 654311424,
        "downloadedBytes": 19629342,
        "paused": true,
        "error": null
      }
    ]
  }
}
```

- `state` 값: `metadata`(마그넷 해시·메타데이터 받는 중) · `downloading` · `paused` · `completed` · `error` · `interrupted`(서비스 재시작 후 복구됨, 재개 대기)
- **결과에 넣지 않는 것**: 원본 마그넷/URL, 트래커 주소, passkey, 절대 저장 경로(작업 폴더 이름 `id`만), 피어 IP 목록
- 숫자는 정수로 반올림(속도 B/s, 바이트), `tasks`는 최대 10개, 결과 JSON은 수 KB 이내(결과 상한 8MB와 무관하게 작다)
- 요약 필드(`active`, `total`, `progress`, `downloadRateBps`, `uploadRateBps`, `error`)는 brief 요구의 최소 집합이다

### 7.4 `state` 명령 응답 확장

기존 `state` 결과(`url`, `title`, `video`, `readyState`, `serviceRunning`, `screenAwake`, `standby`, `activityVisible`, `mode`, `pollIntervalMillis`)에 다음을 더한다.

```json
"torrent": {
  "active": 1,
  "total": 2,
  "progress": 0.42,
  "downloadRateBps": 1240000,
  "uploadRateBps": 0,
  "error": null
}
```

- `StateProbe.merge(...)`에 `torrent` 맵 하나를 추가하는 최소 변경. 작업이 없으면 `{ "active":0, "total":0, ... }`.
- 파일 이름·마그넷은 `state`에 넣지 않는다(간략 요약만).

### 7.5 폴링 주기

- 기존 폴링(`ACTIVE` 3초 / `STANDBY` 30초, 실패 시 3→6→12…60초 백오프)은 **변경 없음**. 토렌트 진행률이 올라간다고 폴링을 더 자주 하지 않는다(Worker KV·배터리 보호).
- `torrent_add`·`torrent_pause`·`torrent_resume`·`torrent_remove`는 결과가 돌아오면 기존처럼 300ms 뒤 다음 `/next`로 넘어간다.
- 30초 대기 중에 보낸 `torrent_add`는 최대 30초 뒤 실행된다. 즉시 반응이 필요하면 기존 `resume`으로 활성 모드로 올린 뒤 보내면 된다.

### 7.6 호환·배포 순서

| 조합 | 동작 |
| --- | --- |
| 새 Worker + 구 앱(≤0.4.1) | 구 앱이 모르는 명령을 `CommandParser`에서 `Bad`로 거부 → `POST /result`에 `ok:false, "허용되지 않은 명령입니다: torrent_add"` 저장. 다른 명령은 정상 |
| 구 Worker + 새 앱 | Worker가 `400 허용되지 않은 명령입니다`로 거부. 다른 명령은 정상 |
| 새 Worker + 새 앱 | 전체 동작 |

→ **Worker를 먼저 재배포한 뒤 새 앱 APK를 배포**하는 순서가 안전하다(기존 v0.4.0 배포 때와 같은 원칙).

---

## 8. 안전장치·보안·합법 이용 원칙

1. **합법·공개 자료 전용** — README·앱 안내·설계 모두에 명시한다. 검색·추천·트래커 목록·불법 사이트 연동은 제공하지 않는다. 명령은 인증된 소유자(Bearer 토큰)가 넘긴 정확한 마그넷/공식 `.torrent` URL만 받는다. “토렌트 검색해줘”, “불법 공유 사이트 마그넷 자동 수집” 같은 요구는 구현하지 않는다(기존 `marumaru` 저작권 요청을 거절한 원칙과 동일).
2. **업로드(시딩) 기본 비활성** — 세션 업로드 상한 16 KiB/s, `finished`/`seeding` 도달 시 자동 일시정지. 배터리·데이터·저작권 노출을 줄인다.
3. **Wi‑Fi 전용 기본** — 종량제 회선에서 모르게 대용량을 받지 않는다.
4. **용량·개수·여유 공간 상한** — §5.4. 공기계 저장 공간을 말라 죽이지 않는다.
5. **라우터·근거리 노출 최소화** — UPnP/NAT‑PMP/LSD 비활성, 릴레이 구조(인바운드 포트 없음) 유지.
6. **로그·메타데이터·결과에 민감 정보 미노출**
   - 마그넷의 `tr=`(트래커)에는 passkey가 들어갈 수 있다. 로그·`torrent_status`·`state`·`torrents.json`에는 원본 URI를 저장/반환하지 않는다. 표시용으로 필요하면 `TorrentPolicy.redactUri()`가 `magnet:?xt=urn:btih:<앞 8자>…` 수준으로만 남긴다.
   - `TorrentStore`의 `tasks.json`에는 `id`, `name`(정제), `state`, `addedAt`, `pausedByUser`, `error` 코드만 둔다. 리줌 데이터·세션 파일은 앱 내부 `filesDir/torrents/session/`에만 libtorrent가 쓰게 둔다.
   - 진행 로그는 상태 전이와 오류 코드만 남기고(디버그 로그도) URI·트래커·피어 IP를 남기지 않는다. 상주 알림에도 파일 이름·URI를 넣지 않는다.
   - 결과(`POST /result`)는 Worker KV에 600초 저장되므로 최소 필드만 담는다(§7.3).
7. **다운로드 파일을 실행·열람하지 않음** — 받은 파일을 `Intent`로 열거나 WebView에 띄우지 않는다. WebView는 기존처럼 `setAllowFileAccess(false)`·`setAllowContentAccess(false)` 유지. 악성 `.torrent`가 만든 파일 이름이 다른 경로를 건드리지 못하게 §5.3 검증.
8. **HTTPS만** — `.torrent` URL은 `https://`만(기존 `open`·릴레이와 같은 원칙, `usesCleartextTraffic="false"` 유지). 리다이렉트도 `https://`만 허용하고 최대 3회, 본문 2MiB 상한.
9. **권한 최소화 회귀 방지** — CI `aapt2 dump permissions` 검사에 `MANAGE_EXTERNAL_STORAGE|WRITE_EXTERNAL_STORAGE|READ_EXTERNAL_STORAGE`를 금지 목록으로 추가한다. 매니페스트에 해당 권한이 들어오면 CI 실패.

---

## 9. RAM 누수·수명주기

### 9.1 소유와 참조 규칙

- `TorrentManager`·`LibtorrentEngine`은 `RemoteService` 소유이며 `applicationContext`만 받는다(가능하면 Context 자체도 저장하지 않고 저장 경로 문자열만 받는다). Activity·Window·View·WebView 참조 금지.
- 정적 싱글톤(`object`)에 세션·컨텍스트·스냅샷을 두지 않는다. `TorrentManager`는 서비스 필드, 상태 공유는 기존 `RemoteWebState.store`(순수 데이터 스냅샷)만 사용.
- libtorrent4j `SessionManager`는 `AlertListener`를 등록한다. `stop()`에서 `sessionManager.removeListener(listener)` → `sessionManager.stop()` 순서로 정리한다.

### 9.2 스레드와 정리 순서

```
RemoteService.cleanup() / onDestroy()
  1. (필요 시) handler.removeCallbacks(tick) — 1초 tick 중지
  2. TorrentManager.stop()
       a. 엔진 스레드에 "모든 활성 작업 일시정지 + 리줌 저장" 요청(최대 2초 대기, 실패해도 계속)
       b. LibtorrentEngine.stop():
            - alert listener 해제
            - SessionManager.stop() (세션·네이티브 메모리 해제)
            - 전용 HandlerThread.quitSafely(), 2초 후 join(남으면 interrupt)
            - 스냅샷·콜백 참조 null
       c. TorrentStore에 최종 메타데이터 저장(원자적 temp+rename)
       d. releaseTorrentWakeLock()
  3. 기존 cleanup(): stopPolling() → RemoteWebContainer.destroy() → releaseLocks() → 상태 초기화
```

- `TorrentManager`의 1초 스냅샷 갱신 타이머는 서비스 `handler`(메인) 또는 엔진 스레드에서 돌고, `stop()`에서 `removeCallbacks`/`quitSafely`로 확실히 끊는다. `stop()`은 여러 번 불려도 안전(idempotent)하다.
- `RemoteService.onDestroy`는 기존처럼 `lifecycle` 판단과 무관하게 `cleanup()`을 부르므로, 시스템 종료·알림 중지·`onTimeout` 어느 경로에서도 `TorrentManager.stop()`이 한 번은 실행된다.
- **예외 격리**: libtorrent4j 네이티브 예외(`Error`/`RuntimeException`)가 서비스 전체를 죽이지 않게 `LibtorrentEngine` 공개 메서드를 `runCatching`으로 감싸고 `TorrentFailure`로 돌려준다. 네이티브 라이브러리 로드 실패(`UnsatisfiedLinkError`) 시 토렌트 명령만 실패(“이 기기의 ABI에서 토렌트 엔진을 불러올 수 없습니다”)하고 웹 기능은 계속 돈다.
- **복구 정책**: 서비스가 새로 시작되면 `TorrentStore`의 작업 목록을 `interrupted`(일시정지)로 복원하고 자동으로 네트워크를 쓰지 않는다. 사용자가 `torrent_resume`을 보내면 이어 받는다(예기치 않은 종량제 사용·배터리 사용 방지). 완료 파일은 목록에 `completed`로 남는다.

### 9.3 검증 방법

- JVM 단위 테스트: `FakeTorrentEngine`으로 `TorrentManager.stop()` 후 ① 콜백·타이머 0건 ② 엔진 `stop()` 정확히 1회 ③ 활성 수 변화에 따른 WakeLock 콜백(true→false) ④ 복구 시 `interrupted` 상태 확인
- 실기기(까비 검수): 10회 반복 `torrent_add`(작은 공개 토렌트) → 완료/제거 → `adb shell dumpsys meminfo com.kkabi.remoteweb`로 Java Heap + Native Heap Pss 비교(증가 추세 없음), `adb shell dumpsys power | grep kkabiRemoteWeb`로 토렌트 락 해제 확인
- LeakCanary는 debug 빌드에만(기존 운영 규칙과 동일, PR 산출물에는 넣지 않음)

---

## 10. 상태 표시(최소 UI 변경)

기존 UI 원칙(기능 삭제·단순화 없이, 상세 줄은 `자세히` 안에 유지)을 따른다.

- `RemoteSnapshot`에 `torrentSummary: TorrentSummary? = null`(active, total, progressPercent, downloadRateBps, uploadRateBps, error)
- 상세 줄(`detailsPanel`) 맨 아래 `torrentLine` 추가:
  - 작업 없음: `토렌트: 없음`
  - 활성: `토렌트: 1개 받는 중 · 42% · 1.2 MB/s` (일시정지·완료가 있으면 `· 총 2개`)
  - 오류: `토렌트: 1개 오류 · 저장소 여유 공간 부족`
- 알림 본문(`StatusText.notificationBody`)은 활성 작업이 있을 때만 한 줄 덧붙임: `토렌트 1개 · 42% · 1.2 MB/s` (파일 이름·URI 없음). 테스트로 URI·토큰·파일 이름이 없음을 확인.
- 설정 패널에 체크박스 “Wi‑Fi에서만 토렌트 받기”(기본 ON, `TorrentSettingsStore`에 저장) — 선택 사항. 저장 경로·여유 공간은 상세 줄 또는 설정 패널에 한 줄(`저장 위치: 앱 전용 폴더 · 여유 18GB`).
- **추가 버튼 없음**: 추가·제어는 원격 명령으로만 한다(앱 화면을 넓게 유지). 필요하면 후속 PR에서 “받은 파일 목록” 카드 추가.

---

## 11. 테스트 계획

### 11.1 Worker (`worker/test/worker.test.ts`, `node --test`)

| 묶음 | 확인 내용 |
| --- | --- |
| 명령 허용 목록 | `torrent_add/status/pause/resume/remove`가 202로 큐에 들어감. 16종 목록 유지 |
| `torrent_add` 검증 | 정상 마그넷(v1 40 hex·32 base32, v2 `btmh:1220` 64 hex) 통과 / `magnet:` 아님·`xt` 없음·길이 초과·공백·제어문자 400 / 정상 `https://…/x.torrent` 통과 / `http://`·`.torrent` 아님·userinfo 포함·길이 초과 400 / `name` 120자 초과·비문자열 400 |
| id·기타 검증 | `torrent_pause/resume/remove`에 `id` 누락·대문자·길이 오류 400 / `deleteFiles` 비불리언 400 / `torrent_status` 인자 없음·정상 id 통과 |
| 큐 상한 | 32건 초과 시 429, 만료 항목은 자리에서 제외 |
| 결과 계약 | 토렌트 명령 결과 `data`가 8MB 이하 저장, `cmd` 이름 검증 유지 |
| 회귀 | 기존 34개(401·TTL·FIFO·`list` 0회·빈 큐 쓰기 0회 등) 그대로 통과 |

### 11.2 앱 JVM 단위 테스트 (`app/src/test/...`, JUnit4)

| 파일 | 확인 내용 (대략 35~45건) |
| --- | --- |
| `TorrentPolicyTest` | 마그넷/`.torrent` URL 파싱(정상·거부 각각), 길이 경계, `redactUri`가 트래커·passkey를 지움, 표시 이름 정제(제어문자·120자 절단), 경로 탈출 차단(`../`, `/abs`, `..\\`, NUL), `id` 형식, 요약 문구(0개·활성·완료·오류), 속도·용량 표기 |
| `TorrentCommandParserTest` | `CommandParser.parseEnvelope`로 5종 파싱, 잘못된 인자 거부, 기존 11종 회귀 없음, `CommandName.label` |
| `TorrentCapacityTest` | 동시 활성 3개 초과 거부, 전체 10개 초과 거부, 여유 공간 1GiB 미만 거부, 1.10 여유 배수, Wi‑Fi 아님 거부 |
| `TorrentWakeLockPlanTest` | 활성 수>0일 때만 락 유지, 완료·일시정지로 0이 되면 해제 콜백, `sleep`은 토렌트 상태를 바꾸지 않음 |
| `TorrentManagerTest` | `FakeTorrentEngine`으로 add/status/pause/resume/remove 흐름, 중복 추가(`duplicate:true`), 15초 타임아웃, `stop()` 후 콜백·호출 0건, 복구 시 `interrupted` |
| `StateProbeTorrentTest` | `state` 병합에 `torrent` 요약이 들어가고 URL·토큰·파일 이름이 없음 |
| `StatusTextTorrentTest` | 알림·상세 줄 문구에 URI·파일 이름·토큰이 없음 |

### 11.3 정적·CI 검사

- `./gradlew testDebugUnitTest` (기존 227 + 신규), `lintDebug`, `assembleDebug` — APK 바이트 기록
- Worker `npm run typecheck` · `npm test`
- `aapt2 dump permissions` — 7종 유지, 위험 권한·저장소 권한 0건(금지 패턴에 `MANAGE_EXTERNAL_STORAGE|WRITE_EXTERNAL_STORAGE|READ_EXTERNAL_STORAGE` 추가)
- `unzip -l app-debug.apk | grep libtorrent4j` — ABI별 `.so`가 의도한 것만 들어갔는지
- `readelf -lW`(추출한 `.so`) — 16KB 정렬(0x4000) 확인

### 11.4 실기기 검수 체크리스트 (까비)

1. 공기계 ABI(`ro.product.cpu.abi`) 기록, 새 APK 설치(기존 서명 키로 덮어쓰기 가능한지)
2. `torrent_add`(공식 리눅스 ISO 마그넷) → `torrent_status`에 `metadata` → `downloading` 전이, 속도·진행률 갱신
3. `sleep` 전송 → 화면 꺼짐(밝기 원복) → 10분 이상 지켜도 `torrent_status` 진행률 증가, `dumpsys power`에 `kkabiRemoteWeb:torrent` 유지
4. 완료 시 자동 시딩 정지·`uploadRateBps` 0, **토렌트 락 해제**(`dumpsys power`), `torrent_status` `completed`
5. `torrent_pause` → 진행 멈춤·락 해제, Wi‑Fi 끊김 시 자동 일시정지·복귀 시 재개
6. `torrent_remove`(`deleteFiles:false` → 파일 보존 / `true` → 작업 폴더 삭제)
7. 서비스 알림 `중지`·`onTimeout` 시나리오(가능하면 `adb shell cmd activity ...` 또는 6시간 도달)에서 안전 일시정지·락 해제·재시작 후 `interrupted` 복구
8. 10회 add/remove 후 `dumpsys meminfo` Java·Native Pss 추세 없음
9. 앱 상세 줄·알림·`state` 응답에 파일 이름·마그넷·트래커·토큰 미노출
10. Wi‑Fi 아닌 모바일 데이터에서 `torrent_add` 거부 문구

---

## 12. 단계적 PR 분할안

### PR A — 프로토콜·정책·인터페이스 (네이티브 의존 없음, APK 크기 변화 없음)

**목표**: 원격 프로토콜과 앱 쪽 검증·정책·추상화·테스트를 먼저 넣어 계약을 굳힌다. 라이브러리를 아직 붙이지 않아 PR 크기·검수 범위가 작고, APK 크기·권한 변화 0을 확인할 수 있다.

- `worker/src/commands.ts`: `ALLOWED_COMMANDS` 16종, `TORRENT_COMMANDS`, `validateArgs` 5종, 상수(`MAX_URI_LENGTH` 등)
- `worker/src/store.ts`: 큐 상한 32건 + 초과 시 오류(`EnqueueResult` 또는 `queueFull` 판정), `index.ts`에서 429 응답
- `worker/test/worker.test.ts`: §11.1 테스트, `worker/README.md` 명령 표 갱신
- `app/.../relay/RelayCommand.kt`: `CommandName` 5종 + `isTorrentCommand`, 인자 접근자, `CommandParser.validate`
- `app/.../torrent/TorrentEngine.kt`(인터페이스·데이터 클래스), `TorrentPolicy.kt`, `TorrentLimits.kt`
- `app/.../relay/TorrentControl.kt`(인터페이스) + 테스트용 `FakeTorrentControl`
- `app/.../state/RemoteWebState.kt`·`RemotePowerPlan.kt`·`StateProbe.kt`·`StatusText.kt`: 토렌트 요약 필드·문구(엔진이 없으면 0개 요약)
- `app/.../relay/WebCommandRunner.kt`: 토렌트 명령 디스패치(제어 창구가 `null`이면 “토렌트 엔진이 준비되지 않았습니다” 실패)
- 테스트: `TorrentPolicyTest`, `TorrentCommandParserTest`, `TorrentCapacityTest`, `StateProbeTorrentTest`, `StatusTextTorrentTest`
- 문서: `README.md`(명령 16종 중 5종은 “PR B에서 동작”), `AI/TASKS.md` 새 마일스톤

**수용 기준**: 앱·Worker 전체 테스트 통과, `assembleDebug` APK 크기·권한 7종 그대로, 새 Worker가 구 앱과 호환(새 명령은 구 앱이 실패 결과로 응답). Worker 먼저 재배포 가능.

### PR B — libtorrent4j 연동·서비스 통합·저장소·락·UI

**목표**: 실제 다운로드 동작과 슬립 유지·안전장치를 완성한다.

- `app/build.gradle.kts`: `libtorrent4j` + Android ABI jar(§4.3), `abiFilters`, `versionCode 6` / `versionName "0.5.0"`
- `proguard-rules.pro`: JNI keep 규칙
- `torrent/LibtorrentEngine.kt`: 세션 설정(업로드 상한·UPnP/NAT‑PMP/LSD 비활성·저장 경로·리줌), 마그넷/`.torrent` 추가, 메타데이터 검증, 경로 탈출 차단, 완료 시 자동 일시정지, `stop()`
- `torrent/TorrentManager.kt`: 명령 처리, 1초 스냅샷 캐시, 활성 수 콜백, 용량·공간·Wi‑Fi 정책, 복구(`interrupted`), `TorrentStore`
- `service/RemoteService.kt`: `TorrentManager` 배선, 토렌트 전용 WakeLock(§6.3), `DeviceControl.status()`에 요약 병합, `onTimeout` 안전 일시정지, `cleanup` 정리, 알림 요약
- `ui/MainActivity.kt`·`activity_main.xml`·`strings*.xml`: 상세 줄 `토렌트:`, (선택) Wi‑Fi 전용 체크박스
- `.github/workflows/ci.yml`: APK 크기 기록, 금지 권한 패턴 확장, `.so` 목록 확인
- 테스트: `TorrentWakeLockPlanTest`, `TorrentManagerTest`(Fake 엔진), `StateProbeTorrentTest` 보강
- 문서: `README.md`(토렌트 기능·저장 위치·안전 원칙·크기), `AI/CHANGELOG.md`(실측 APK 크기·`.so`·정렬·권한·테스트 수), `AI/TASKS.md`

**수용 기준**: 테스트·린트 통과, `aapt2` 권한 7종 유지, APK 실측 크기·ABI 기록, §11.4 실기기 검수 통과(RAM 누수 포함), 까비 검수 후 `main` 병합·Worker 재배포·동일 서명 APK 빌드.

### PR C (선택, 필요할 때만) — 운영 개선

- 안드로이드 15 6시간 제한이 실제로 걸리면 `FOREGROUND_SERVICE_SPECIAL_USE` 전환(까비 합의 후)
- 완료 파일 `MediaStore.Downloads` 내보내기, 속도 제한 명령(`torrent_limit`), 앱 내 받은 파일 목록 카드

**순서**: 설계 검수 → PR A → PR B(공기계 ABI·16KB 확인 반영) → 까비 검수·병합 → Worker 재배포 → 동일 서명 APK 빌드·전달.

---

## 13. 위험과 대응

| 위험 | 영향 | 대응 |
| --- | --- | --- |
| APK 34MB 증가·구형 공기계 ABI 불일치 | 설치 거부/용량 부담 | 공기계 ABI 확인 후 `abiFilters` 결정, 최소 arm64 단독 21MB 가능 |
| Android 15 `dataSync` 6시간 제한 | 장시간 다운로드 중단 | `onTimeout`에서 안전 일시정지·리줌 저장, 재개 가능. 필요 시 `specialUse` 전환(까비 결정) |
| libtorrent4j 2.1.0-38의 16KB 페이지 미정렬 | Android 15 일부 기기 로드 실패 | PR B에서 `readelf` 확인, 문제 시 FrostWire `jlibtorrent 2.1.3.4`(16KB 명시)로 교체 |
| libtorrent4j jar 안 `.so` 패키징 이슈 | 빌드 실패 또는 ABI 누락 | 첫 빌드에서 `unzip -l` 확인, 필요 시 AAR/FrostWire로 전환 |
| 악성 `.torrent` 경로 탈출·파일 덮어쓰기 | 저장소 밖 파일 손상 | 작업별 폴더 + 메타데이터 파일 경로 검사 + canonical 경로 검증 후에만 삭제 |
| 마그넷 트래커 passkey 노출 | 개인 트래커 키 유출 | 결과·상태·알림·로그·`tasks.json`에 원본 URI 미저장, 필요 시 마스킹만 |
| 배터리·데이터 소모 | 공기계 방전·요금 | Wi‑Fi 전용 기본, 업로드 상한·시딩 중지, 완료·정지 시 락 해제, 최대 3개·8GB 상한 |
| RAM 누수(네이티브 세션·alert 스레드) | 장시간 실행 후 OOM | 서비스 수명주기 귀속, `stop()` 순서 고정, 반복 테스트 `dumpsys meminfo`, `TorrentManagerTest` |
| KV 무료 한도 | `/next` 500(과거 장애) | 폴링 주기 변경 없음, 토렌트 때문에 `/cmd`·`/result` 추가 호출 없음, 큐 상한 32건 |
| 불법 저작물 악용 | 정책·법적 위험 | 검색·색인 없음, 소유자 직접 입력만, 합법·공개 안내, 시딩 기본 끔 |

---

## 14. 검수 결과 — 확정 결정 사항 (2026-12-18 06:54)

까비(주민균 님 측 피클)가 설계 검수 결과로 아래 6가지를 확정했습니다. 중점 검수 항목은 ① `tasks.json`·로그·알림·결과에 마그넷 원본·트래커 passkey 미노출, ② `TorrentManager.stop()` 시 `SessionManager`·스레드·리스너·`TorrentWakeLock` 누수 없이 100% 해제입니다(②는 PR B).

1. **네이티브 래퍼 — `libtorrent4j 2.1.0-38` (1순위 확정)**: PR B에서 `readelf -lW`로 `.so` 16KB 정렬(`0x4000`)을 확인한 뒤, 문제가 있으면 `TorrentEngine` 뒤에서 FrostWire `jlibtorrent 2.1.3.4`로 교체한다.
2. **ABI 구성 — `arm64-v8a` + `armeabi-v7a` (단일 APK, 약 34MB)**: 공기계 ABI 확인 전까지 호환성을 위해 두 ABI를 함께 넣는다. 실제 공기계가 모두 `arm64-v8a`로 확인되면 추후 줄이는 것을 검토한다.
3. **Android 15 `dataSync` 6시간 제한 — 옵션 A**: 기존 `dataSync` 타입 유지 + `onTimeout`에서 안전 일시정지(권한 추가 0). 실사용에서 6시간 제한이 자주 걸릴 때 PR C에서 `FOREGROUND_SERVICE_SPECIAL_USE`를 검토한다.
4. **저장 위치 — 앱 전용 외부 저장소**: `getExternalFilesDir(DIRECTORY_DOWNLOADS)/torrents/`(권한 0). 공용 `Downloads/` 내보내기가 필요해지면 PR C에서 `MediaStore.Downloads`로 붙인다.
5. **기본 정책값 — 제안 그대로**: 시딩 기본 끔·16 KiB/s 상한, Wi‑Fi 전용 기본 ON, 동시 3개·총 8GB·여유 1GB, 서비스 재시작 시 `interrupted` 수동 재개.
6. **버전·문서 위치 — PR B `v0.5.0`(`versionCode 6`)**, 이 설계 문서를 PR A에 `AI/DESIGN-torrent.md`로 포함한다.

---

## 15. 참고 자료

- 저장소 내부(기준 `ed0be16`): `README.md`, `AI/TASKS.md`, `AI/CHANGELOG.md`, `app/build.gradle.kts`, `app/src/main/AndroidManifest.xml`, `app/src/main/java/com/kkabi/remoteweb/service/RemoteService.kt`, `relay/RelayCommand.kt`, `relay/WebCommandRunner.kt`, `relay/DeviceControl.kt`, `state/FgsTypePlan.kt`, `state/RemotePowerPlan.kt`, `state/RemoteMode.kt`, `state/StatusText.kt`, `relay/StateProbe.kt`, `ui/MainActivity.kt`, `res/layout/activity_main.xml`, `worker/src/commands.ts`, `worker/src/index.ts`, `worker/src/store.ts`, `worker/README.md`, `.github/workflows/ci.yml`
- libtorrent4j (aldenml): <https://github.com/aldenml/libtorrent4j> — MIT, Android ABI별 jar, 2.1.0-38(2025-09-14, arm64 jar 6,249,092B·arm jar 5,429,948B), 2.1.0-39(2026-02-07)부터 최소 Android API 28. 2026-12-18 Maven Central `2.1.0-38` jar를 직접 내려받아 `.so` 크기·무압축 용량 확인
- FrostWire jlibtorrent: <https://github.com/frostwire/frostwire-jlibtorrent> — 2.1.3.4(2026-12-16), Android AAR 63.1MB(4 ABI), arm64 jar 5.95MB·arm 5.13MB, Android API 26+, 16KB 페이지 크기 호환 명시
- LibreTorrent 4.0 릴리스(참고 실측): <https://github.com/proninyaroslav/libretorrent/releases/tag/4.0> — libtorrent4j 2.1.0-37, arm64-v8a APK 22.4MB · armeabi-v7a 19.7MB · all 68.9MB
- Android Foreground Service 제한(Android 14/15 `dataSync` 6시간, `specialUse`): Android 공식 문서 “Foreground service types”·“Foreground service timeout”
- Android 스코프드 스토리지(`getExternalFilesDir`, `MediaStore.Downloads`): Android 공식 문서 “Access app-specific files”·“Storage access framework / MediaStore”

---

*이 문서는 2026-12-18 설계 초안을 까비 검수의 확정 결정 사항과 함께 `AI/DESIGN-torrent.md`로 저장소에 포함한 것입니다. PR A는 프로토콜·정책·인터페이스 계층만 구현하며 네이티브 의존성(`libtorrent4j`)과 `TorrentManager` 구현은 PR B(`v0.5.0`) 범위입니다.*
