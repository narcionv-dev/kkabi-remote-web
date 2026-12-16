# AI/TASKS — 역할 분담과 MVP 마일스톤

이 문서는 `kkabi-remote-web`(까비 리모트 웹)의 공동 작업 기준입니다. 작업을 시작하기 전에 이 파일과 `README.md`를 읽고, 진행 상황은 이 파일의 체크박스로 맞춥니다.

## 1. 역할 분담

| 파트 | 담당 | 범위 |
| --- | --- | --- |
| **구현 PR** | 까바(`@narcion-spec`) 및 참여 AI | Android 모듈(`app/`), WebView 제어, Foreground Service·WakeLock, Cloudflare Worker(`worker/`), GitHub Actions CI, 테스트 |
| **검수·병합·전달** | 까비 | PR 리뷰, RAM 누수·권한·토큰 처리 점검, `main` 병합(직접 푸시 허용), 최종 APK 검증·전달 |

### 운영 규칙

1. **PR 단계에서는 APK를 만들지 않습니다.** `main` 병합 후 최종본만 한 번 빌드해 검증하고, APK 파일은 **한 사람만** 전달합니다(한도가 넉넉한 쪽).
2. **매 빌드 전 RAM 누수 점검은 필수**입니다. 점검 없이 통과시킨 PR은 병합하지 않습니다.
3. **파일명·릴리스 이름은 까비가 정합니다.** 같은 파일을 양쪽이 동시에 수정하지 않습니다(작업 전 `git pull`).
4. **토큰·키·keystore는 커밋하지 않습니다.** Worker secret과 앱 `EncryptedSharedPreferences`에만 둡니다.
5. 위험 권한(`AccessibilityService`, `SYSTEM_ALERT_WINDOW`, `READ_SMS` 등)은 **넣지 않습니다.** 필요해 보이면 먼저 제안하고 합의합니다.
6. 화면이 통째로 바뀌는 변경(구조·설정 화면 전면 교체)의 병합은 사용자 확인을 받습니다.

### 완료 정의 (Definition of Done)

- [x] `./gradlew assembleDebug` 성공, 단위 테스트 통과 (2026-12-16: 52개 통과)
- [x] 위험 권한 0건 (`AndroidManifest.xml` 확인)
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

- [ ] `worker/` Wrangler 프로젝트(`wrangler.toml`, `src/index.ts`), KV 네임스페이스 `CMDQ`·`RESULTS`
- [ ] `POST /cmd` — Bearer 검증 → KV에 명령 저장(id, cmd, args, TTL 120초)
- [ ] `GET /next` — 앱이 폴링, 대기 명령 1건 원자적 꺼내기(중복 실행 방지)
- [ ] `POST /result` — 실행 결과 저장, `GET /result/:id`로 조회
- [ ] 명령 5종 구현: `open`, `click`, `eval`, `state`, `screenshot`
- [ ] 앱 쪽: 3초 폴링 루프(지수 백오프), 실패 시 재시도, 명령 실행은 메인 스레드 WebView API로
- [ ] `screenshot`: `PixelCopy` → JPEG(품질 60, 최대 1080px) → base64 업로드
- [ ] 배포 문서: `wrangler secret put RELAY_TOKEN`, 앱에 토큰 입력 경로(설정 화면)

**DoD**: 외부에서 `open`→`state`→`screenshot` 순으로 보내 실제 화면·재생 상태가 돌아오고, 잘못된 토큰은 401.

### ③ 릴리즈·고정 서명 CI 및 APK 검증

- [ ] `.github/workflows/build-apk.yml`: `main` 푸시·PR에서 `assembleDebug` + `testDebugUnitTest` + 아티팩트 업로드
- [ ] 고정 서명: keystore는 GitHub Secrets(`KEYSTORE_BASE64`, `KEYSTORE_PASSWORD`, `KEY_ALIAS`, `KEY_PASSWORD`)로 주입, `app/build.gradle.kts`가 없으면 debug 서명으로 폴백
- [ ] 릴리스 빌드(`release.yml` 또는 태그 트리거): `assembleRelease` → 아티팩트 + SHA-256 체크섬
- [ ] RAM 누수 점검 스크립트(`scripts/memcheck.sh` 또는 수동 절차 문서화): 설치 → 10회 open/close → `dumpsys meminfo` 비교
- [ ] APK 검증 기록: `AI/CHANGELOG.md`에 버전·커밋 SHA·누수 수치·권한 목록

**DoD**: 태그 하나로 서명된 APK가 나오고, 검증 기록이 저장소에 남는다.

## 3. 진행 기록

| 날짜 | 내용 | 상태 |
| --- | --- | --- |
| 2026-12-16 | 저장소 개설, README·AI/TASKS 초기 문서, `@narcion-spec` push 권한 초대 | 완료 |
| 2026-12-16 | ① Android 골격 + 릴레이 설정 구조 구현(`feat/android-skeleton`) — 로컬 테스트 52개·`assembleDebug` 통과, 실기기 누수 점검 대기 | PR 검수 대기 |
|  | ② Worker 릴레이 + 명령 API | 대기 |
|  | ③ 릴리즈 CI·APK 검증 | 대기 |

## 4. 참고

- 사용자 선택(2026-12-16 10:29): 공기계 원격 실행 앱 중 **웹·VOD 전용 APK** 방식, 연결 통로는 **방법 A(Cloudflare Worker 중계)**.
- 까비 요청(2026-12-16): ① 단계에 **범용 릴레이 설정 구조**(누구나 자기 Worker URL·Bearer 토큰 입력, 토큰은 Keystore 암호화 저장·마스킹, 상태 화면에 설정됨/미설정)를 함께 넣는다.
- 대상 기기: 공기계 안드로이드폰, 한국 회선(집·매장 와이파이) 상시 연결.
- 주 사용 목적: 협회 보수교육 VOD 재생 확인, 이후 웹 기반 업무(체험단·설문·쇼핑 등) 자동화에도 같은 API를 재사용할 수 있음.
