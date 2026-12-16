# 까비 리모트 웹 (kkabi-remote-web)

공기계 안드로이드폰을 한국 회선(집·매장 와이파이)에 물려 두고, 원격에서 **웹 페이지 열기 · 클릭 · 입력 · 재생 상태 확인 · 화면 캡처**를 지시해 대신 실행하는 앱입니다.

협회 보수교육 VOD처럼 **한국 회선에서만 정상 재생되는 콘텐츠**를 공기계가 실제로 재생하고, 까비가 Worker 중계를 통해 원격으로 조작·확인합니다.

## 왜 필요한가

2026-12-16 아침, 원격 브라우저에서 협회 보수교육 VOD(`vod.optic.or.kr`)가 0초에서 멈췄습니다. 원인은 로그인·코덱이 아니라 **회선 속도**였습니다 — 영상이 1080p 단일 화질(약 4.6Mbps)인데 10초짜리 조각 하나를 받는 데 85초 이상 걸려, 다운로드가 재생 속도를 따라가지 못했습니다. 원격 브라우저의 서버 위치·회선은 바꿀 수 없으므로, **한국 회선에 물린 실제 기기**가 재생을 맡는 쪽으로 방향을 정했습니다.

앱은 **본인 계정의 실제 재생·시청을 돕는 도구**입니다. 시청 없이 진도율·출석을 조작하는 용도로는 쓰지 않습니다(그런 요청은 구현하지 않습니다).

## 구성

```
[까비 / 원격 브라우저]          [Cloudflare Worker 중계]            [공기계 Android 앱]
 명령 생성  ───────────────▶  POST /cmd   (Bearer 인증)  ──▶  KV 큐
 결과 확인  ◀───────────────  GET /result/:id  ◀──  앱: GET /next → 실행 → POST /result
                                                         (3초 주기 폴링)
```

- **인바운드 포트 개방 없음**: 앱이 3초마다 Worker에 폴링하고 명령을 가져가는 구조라 NAT·통신사 망 뒤에서도 그대로 동작합니다. Termux·터널 설치가 필요 없습니다.
- **Foreground Service(`dataSync|mediaPlayback`) + `PARTIAL_WAKE_LOCK`**: 화면이 꺼지거나 다른 앱이 앞에 있어도 재생과 폴링이 끊기지 않습니다. 영상이 **재생 중일 때만 `mediaPlayback`** 타입으로 올리고, 일시정지·종료되면 `dataSync`로 내립니다(Android 15의 `dataSync` 하루 6시간 제한을 피하면서, 놀 때는 재생 서비스로 선언하지 않음). 재생 중에도 시스템이 `onTimeout`을 부르면 스스로 정리해 멈추고, 다시 시작하면 마지막 주소로 복구합니다.
- **화면 꺼짐 방지(v0.3.0)**: 서비스가 실행 중이고 앱 화면이 앞에 있을 때 `FLAG_KEEP_SCREEN_ON`으로 자동 슬립을 막고, 필요하면 **최저 밝기**(0.01)로 낮춰 번인·발열·배터리를 줄입니다. 두 토글은 기본 ON이고 설정은 화면 회전·재시작 뒤에도 유지됩니다. 중지하거나 앱을 벗어나면 플래그를 지우고 밝기를 `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 되돌려 기기 기본 절전·밝기를 덮어쓰지 않습니다.
- **WebView**: 데스크톱/모바일 UA 전환, 미디어 자동재생 허용, 쿠키·세션 유지(로그인 1회), 파일 접근 차단.
- **설정 화면**: 앱 안에서 자기 **릴레이 URL**(`https://…`)과 **Bearer 토큰**을 입력·교체합니다. 특정 도메인·토큰을 코드에 넣지 않아 누구의 Worker든 자기 것으로 쓸 수 있습니다. 토큰은 Android Keystore 기반 `EncryptedSharedPreferences`에만 저장하고, 화면·알림에는 `설정됨 / 미설정`만 표시합니다(원문 미노출).
- **상태 표시(v0.3.0)**: 화면에 연결 상태·URL·재생 시간·**폴링 상세**(최근 확인 시각, 연속 실패 횟수, HTTP 코드, 다음 재시도 간격)를 보여 주고, 같은 요약을 ForegroundService 알림에도 넣습니다(토큰·민감 정보 제외).

## 명령 API (MVP)

| 명령 | 인자 | 동작 |
| --- | --- | --- |
| `open` | `url` | WebView로 이동, `onPageFinished`(최대 15초)까지 대기 후 현재 URL·제목 반환 |
| `click` | `selector` 또는 `x`,`y` | 요소 클릭 (JS 주입 또는 좌표 dispatch) |
| `eval` | `js` | 페이지에서 JS 실행, 직렬화 가능한 결과 반환 |
| `state` | — | 현재 URL·title·`<video>` 상태(`currentTime`·`duration`·`paused`·`readyState`) |
| `screenshot` | — | WebView 영역 픽셀 캡처(`PixelCopy`, 안 되면 `Canvas` draw) → 최대 1080px → JPEG 품질 60 → base64 |

명령·결과는 JSON입니다: `{ "id", "cmd", "args", "ok", "data", "error", "at" }`.
명령은 **1회 실행**(id 재사용·재실행 방지), TTL 만료(명령 120초·결과 600초) 시 폐기합니다.
앱은 3초 주기로 `GET /next`를 폴링하고, 실패하면 3→6→12…최대 60초까지 물러섰다가 성공하면 3초로 돌아옵니다.

Worker 엔드포인트와 배포 절차는 [worker/README.md](worker/README.md)에 정리되어 있습니다.

## 보안 원칙 (필수)

1. **Bearer 토큰 인증** — 모든 Worker 엔드포인트는 `Authorization: Bearer <token>`을 요구합니다. 토큰은 Worker secret(`wrangler secret put`)과 앱의 `EncryptedSharedPreferences`에만 있고, **저장소에 절대 커밋하지 않습니다**(`.dev.vars`, `local.properties`, keystore는 `.gitignore`). 앱 화면·알림·로그에는 토큰 원문을 표시하지 않고 `설정됨 / 미설정`과 마스킹된 길이만 보여 줍니다.
2. **접근성 서비스(AccessibilityService) 미사용** — 조작은 앱 내부 WebView 안에서만 합니다. 위험 권한이 없어 Play 프로텍트·보안 앱 차단 위험이 없습니다.
3. **HTTPS 전용** — cleartext 트래픽 금지, WebView `setAllowFileAccess(false)`·`setAllowContentAccess(false)`, `addJavascriptInterface` 노출 금지(명령 실행은 앱 내부 큐에서만).
4. **레이트 리밋·실패 처리** — 잘못된 토큰은 401(비교는 해시 후 고정 시간), 연속 실패는 지수 백오프. 토큰 재발급 절차를 문서화합니다([worker/README.md](worker/README.md)).
5. **화면 캡처 범위** — MediaProjection 없이 WebView 영역만 캡처합니다. 설정에서 `screenshot` 명령을 막을 수 있고, 비밀번호 입력에 포커스가 있으면 자동으로 거부합니다. 캡처가 비어 있으면 보내지 않고 실패로 돌려줍니다.
6. **매 빌드 전 RAM 누수 점검 필수** — `WebView.destroy()`·`stopSelf()` 경로 확인, 10회 열고 닫은 뒤 `adb shell dumpsys meminfo` 비교, debug 빌드 LeakCanary. 통과하지 못한 빌드는 APK로 전달하지 않습니다.

## 기술 스택

- Android: Kotlin, minSdk 26 / targetSdk 35, AGP 8.7.x, Gradle 8.9
- 모듈: `app/` (Android), `worker/` (Cloudflare Worker, Wrangler)
- APK: `main` 푸시·PR에서 GitHub Actions(`.github/workflows/ci.yml`)가 단위 테스트·`assembleDebug`·Worker 검사를 돌리고 APK를 아티팩트(`kkabi-remote-web-v{versionName}`)로 올립니다. 고정 서명 키를 Secrets(`KEYSTORE_BASE64`·`KEYSTORE_PASSWORD`·`KEY_ALIAS`·`KEY_PASSWORD`)에 넣으면 release APK도 그 키로 서명해 SHA-256과 함께 올립니다(없으면 debug 서명으로 폴백)

## 역할 분담

확정된 분담입니다(2026-12-16). 코드 작성·수정은 까바·주민균 님 양측 전담, 그 밖의 AI는 기술 자료 수급과 의견 제시·전달을 맡습니다.

| 파트 | 담당 | 내용 |
| --- | --- | --- |
| 코드 작성·수정(전담) | 까바(`@narcion-spec`)·주민균 님(`@joomingyun7`) 및 양측 피클 | Android 골격, WebView·Service·WakeLock, Worker 릴레이, 명령 API, CI |
| 검수·병합·APK | 까비(주민균 님 측 피클) | PR 검토, RAM 누수·권한 점검, `main` 병합, 최종 APK 전달 |
| 기술 자료 수급·의견 제시 | 그 밖의 참여 AI | 문서·레퍼런스 조사, 설계 의견, 주민균 님 측 전달(코드 직접 수정 없음) |

세부 마일스톤과 진행 체크리스트는 [AI/TASKS.md](AI/TASKS.md)에 있습니다.
