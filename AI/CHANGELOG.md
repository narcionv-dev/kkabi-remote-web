# AI/CHANGELOG — 빌드·검증 기록

형식: 날짜 · 버전 · 브랜치/커밋 · 통과 항목 · 남은 점검.

## 2026-12-16 · 0.1.0 (debug) · `feat/android-skeleton`

**범위**: MVP ① Android 골격 + (까비 요청) 릴레이 URL·Bearer 토큰 설정 구조

### 구성

- Gradle 8.9 / AGP 8.7.3 / Kotlin 2.0.21, `compileSdk 35`, `minSdk 26`, `targetSdk 35`, `namespace=com.kkabi.remoteweb`
- `RemoteWebContainer` — Application 컨텍스트 소유 WebView. `attachTo`/`detach`로 화면과 분리, `destroy`는 서비스 종료 시 1회
- `RemoteService` — Foreground(`dataSync`) + `PARTIAL_WAKE_LOCK` + `WifiLock`, 알림에 URL·재생 상태/시간, 알림 "중지" → 정리
- `MainActivity` — 상태(연결·URL·제목·재생 시간·마지막 명령·릴레이 설정), 수동 URL, 시작/중지, UA 토글, 릴레이 설정 시트
- 설정 — `RelaySettings`(URL: 일반 Prefs / 토큰: `EncryptedSecretStore` = Keystore `EncryptedSharedPreferences`, 실패 시 `InMemorySecretStore` 폴백), 토큰은 상태·알림·로그에 원문 미노출

### 검증 결과

| 항목 | 결과 |
| --- | --- |
| `./gradlew testDebugUnitTest` | 통과 — 52개 테스트, 실패 0 |
| `./gradlew assembleDebug` | 성공 — `app/build/outputs/apk/debug/app-debug.apk` (약 4.1MB) |
| 위험 권한 | 0건 — APK 병합 매니페스트 권한: INTERNET, ACCESS_NETWORK_STATE, FOREGROUND_SERVICE, FOREGROUND_SERVICE_DATA_SYNC, POST_NOTIFICATIONS, WAKE_LOCK (+androidx 내부 `DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION`) |
| `usesCleartextTraffic` | `false` (HTTPS 전용) |
| 토큰·키 하드코딩 | 0건 (설정 화면 입력 → Keystore 저장) |
| `addJavascriptInterface` | 미사용 |
| RAM 누수 점검(실기기 10회 open/close, `dumpsys meminfo`) | **미실시** — 공기계 연결 전. ① DoD의 실기기 항목으로 남김 |

### 남은 점검 (병합 전)

- 위 RAM 누수 점검(까비, 실기기)
- 화면 회전·백그라운드에서 VOD 재생 유지 실기기 확인
- ② 단계에서 폴링 루프가 붙으면 토큰은 `SecretStore.getToken()`으로만 읽고 로그에 남기지 않는다
