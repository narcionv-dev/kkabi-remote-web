# AI/CHECKLIST-v081-device — v0.8.1 실기기 검증표 (`versionCode 11` → `v0.8.5` `versionCode 15` 추가 항목 포함)

`kkabi-remote-web 안정화 및 SQLite Durable Objects 전환 통합 개발 지시서`의 **§6 실기기 14항목**과
**§3 `dataSync` FGS 생명주기 기록 항목**, **`upload_file` (`Uri.fromFile` + `allowFileAccess=false`) 첨부 검증**을
한 곳에 모은 실기기 검증표다. **v0.8.4**에서 `v0.8.3 upload_file` 실기기 성공 여부와
`앱 전면 + OLED 블랙 오버레이 dataSync 6시간 초과 폴링 유지` 항목을 추가했고(둘 다 **`미확인`**),
**v0.8.5**에서 화면 꺼짐(`SCREEN_OFF`) `sleep`/`wake`/`oled:true` 안전 깨우기와 `BLACK_OVERLAY` 수면 복구 항목을 추가했다(모두 **`미확인`**).

> **상태 원칙**: 이 문서의 14항목과 v0.8.4 추가 항목(A·B), v0.8.5 추가 항목(C~F) 상태는 **모두 `미확인`**이다. 코드·단위 테스트만으로 확인된 것은
> "코드 확인"이지 실기기 확인이 아니다 — 검수자가 실기기에서 직접 확인한 항목만 `확인`/`실패`로 바꾼다.
> 이 PR(v0.8.1)은 APK를 사람에게 전달하지 않으며, 병합 뒤 까비 측 최종 빌드로 검수한다.
> 업로드 첨부의 세부 절차·실패 대안은 [`AI/CHECKLIST-upload.md`](CHECKLIST-upload.md)를 함께 본다.

## 1. 실기기 14항목 (지시서 §6)

| # | 항목 | 확인 내용 | 상태 | 비고(확인 시각·기기·근거) |
| --- | --- | --- | --- | --- |
| 1 | 최소 밝기 | `screenAwake`·최저 밝기(`0.004f~0.01f`) 적용·`-1f` 원복, `sleep`/`wake` 뒤 유지 | **미확인** |  |
| 2 | 화면 꺼짐 | `FLAG_KEEP_SCREEN_ON`·`KEEP_SCREEN_ON` 동작, `onStop`·`onDestroy` 뒤 슬립 복귀 | **미확인** |  |
| 3 | OLED 장시간 동작 | `BLACK_OVERLAY` 장시간(1시간+) 유지·탭/롱프레스/`wake`로 즉시 해제, `visibilityState=visible` | **미확인** |  |
| 4 | watchdog | `WebViewWatchdog` 15초 ping → `HUNG` → reload 1회 → recreate 1회 → cooldown, `onRenderProcessGone` 복구 | **미확인** |  |
| 5 | 업로드 | `POST /upload` → `upload_file` → `onShowFileChooser` → `Uri.fromFile` 첨부(§4 체크리스트), 95초 안 성공·45초 가드 없음 | **미확인** |  |
| 6 | `dataSync` FGS | 기본 FGS 타입이 `dataSync`(재생 중에만 `mediaPlayback`), 알림·`dumpsys activity service` 확인 | **미확인** |  |
| 7 | 6시간 제한 생존성 | Android 15 `dataSync` 하루 6시간 제한을 넘기지 않고 장시간 생존(영상 재생은 `mediaPlayback`, FGS 재분류 금지 유지) | **미확인** |  |
| 8 | `onTimeout` | Android 15 `Service.onTimeout` 호출 시 정리 후 `stopSelf`, `dataSync` 제한 우회용 `mediaPlayback` 재분류 없음 | **미확인** |  |
| 9 | 네트워크 재연결 | Wi‑Fi 끊김/복귀·비행기 모드 뒤 폴링 백오프 복구, `ResultQueue` 재전송 성공 | **미확인** |  |
| 10 | 앱 강제 재시작 | 프로세스 강제 종료·재시작 뒤 `START_STICKY` null 인텐트로 마지막 주소·폴링 복구 | **미확인** |  |
| 11 | Worker 재연결 | Worker 재배포·일시 5xx/429 뒤 다음 폴링·결과 재전송으로 연결 복구 | **미확인** |  |
| 12 | 명령 중복 방지 | 같은 `commandId` 재배달 시 재실행 없이 `duplicate:true` 기존 결과 재전송, `commandId` ACK 타임라인 유지 | **미확인** |  |
| 13 | 명령 유실 방지 | 결과 전송 실패 시 `ResultQueue`(상한 200·2M자) 보관·재전송, 같은 `commandId`로 소비자 재조회 규칙 | **미확인** |  |
| 14 | `needs_login` | 로그인 만료·`login.asp` 복귀 감지 시 `needs_login` 표시·사람 호출 흐름(로드맵 2순위 — 현재 구현 여부와 실동작 기록) | **미확인** |  |

### v0.8.4 추가 확인 항목 (실기기 — 모두 `미확인`)

| # | 항목 | 확인 내용 | 상태 | 비고(확인 시각·기기·근거) |
| --- | --- | --- | --- | --- |
| A | `v0.8.3 upload_file` 실기기 성공 | `v0.8.3` 실제 터치 트리거(`dispatchPointTap`)로 같은 업로드 페이지에서 파일 선택기가 열리고 `onShowFileChooser` → 첨부·저장까지 성공하는지(12-24 실패했던 페이지에서 재확인) | **미확인** |  |
| B | 앱 전면 + OLED 블랙 오버레이 `dataSync` 6시간 초과 폴링 유지 | 앱이 항상 앞에 있는 상태(`ActivityVisibility.visible`) + OLED `BLACK_OVERLAY` 켜짐으로 재생 위장 없이 Android 15 `dataSync` 누적 6시간을 넘겨도 폴링이 유지되는지. 앱을 앞으로 가져오면 한도가 초기화되는지도 기록 | **미확인** |  |

### v0.8.5 추가 확인 항목 (실기기 — 물리 S21 필요, 모두 `미확인`)

| # | 항목 | 확인 내용 | 상태 | 비고(확인 시각·기기·근거) |
| --- | --- | --- | --- | --- |
| C | `SCREEN_OFF` + 잠금 없음에서 `wake` | 화면이 진짜 꺼진 상태(`PowerManager.isInteractive=false`, 스와이프/잠금 없음)에서 원격 `wake` → `wakeResult="wakeup_requested"` · `setShowWhenLocked(true)`+`setTurnScreenOn(true)`(API 26 은 같은 창 플래그) · 최대 5초 wakeup WakeLock 으로 화면이 켜지고 `visibilityState=visible`·활성 폴링 복귀 | **미확인** |  |
| D | `SCREEN_OFF` + 잠금 없음에서 `sleep`/`oled:true` | 화면이 꺼진 상태에서 원격 `sleep` 또는 `oled:true` → 검정 `BLACK_OVERLAY` 아래로 바로 깨어나 `keepScreenOn=true`·밝기 `0.004f`·폴링 지속(이미 덮개가 켜져 있어도 다시 깨우는지 포함) | **미확인** |  |
| E | `SCREEN_OFF` + PIN·패턴 잠금에서 깨우기 | 화면 꺼짐 + 보안 잠금(`isKeyguardSecure=true`)에서 `wake`/`sleep`/`oled:true` → `wakeResult="keyguard_secure"` 로만 보고되고 잠금화면을 건드리지 않음(우회 없음). 사람이 잠금 해제한 뒤에만 `BLACK_OVERLAY` 가 보임 | **미확인** |  |
| F | 포그라운드 복귀 `BLACK_OVERLAY` 복구·플래그 정리 | 서비스 실행 중·저장값 `blackOverlay=true` 에서 Activity 가 `onStart`/`onResume` 으로 돌아오면 `keepScreenOn=true`·밝기 `0.004f`·검정 덮개·시스템 바 숨김 재적용(일시 중단 뒤 복구 포함). 잠금이 풀린 뒤 `showWhenLocked`/`turnScreenOn` 플래그 정리. 서비스 정지 뒤에는 검은 화면이 남지 않음(v0.7.1) | **미확인** |  |

## 2. `dataSync` FGS 생명주기 기록표 (지시서 §3)

실기기에서 서비스 수명주기 동안 아래 값을 시간순으로 기록한다(ADB `dumpsys activity service com.kkabi.remoteweb`,
`dumpsys power`, 앱 화면 `자세히`·`state` 응답, 로그). **각 칸은 실측값만 적는다(모르면 `미기록`).**

| 사건 | 시각(epoch ms / ISO) | FGS 타입 | `onTimeout` 호출 | 마지막 polling | 마지막 수신 | 마지막 실행 | 재연결 시각 | watchdog | 배터리 최적화 | 화면 꺼짐 | 최소 밝기 | OLED | 종료 원인 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 서비스 시작 |  |  |  |  |  |  |  |  |  |  |  |  |  |
| 재생 시작 |  | `mediaPlayback` |  |  |  |  |  |  |  |  |  |  |  |
| 재생 종료 |  | `dataSync` |  |  |  |  |  |  |  |  |  |  |  |
| 네트워크 끊김 |  |  |  |  |  |  |  |  |  |  |  |  |  |
| 네트워크 복귀 |  |  |  |  |  |  |  |  |  |  |  |  |  |
| `onTimeout` |  |  |  |  |  |  |  |  |  |  |  |  |  |
| **앱 전면 + OLED 블랙 오버레이 6시간 초과** | **미확인** | `dataSync` | **미확인** | **미확인** | **미확인** | **미확인** | **미확인** | **미확인** | **미확인** | **미확인** | **미확인** | **미확인** | **미확인** |
| 사용자 `중지` |  |  |  |  |  |  |  |  |  |  |  |  |  |
| 서비스 종료 |  |  |  |  |  |  |  |  |  |  |  |  |  |

기록 항목 설명:

- **시작/종료 시각**: 서비스 `onCreate`/`onDestroy`·`cleanup` 시각.
- **`onTimeout` 호출 여부/시각**: Android 15 `dataSync` 누적 6시간 도달 시 호출 — 호출되면 정리·`stopSelf` 확인.
- **종료 원인**: 사용자 알림 `중지` / `onTimeout` / 시스템 회수 / 앱 강제 종료 / 기타.
- **마지막 polling / 수신 / 실행 시각**: `state` 응답의 `poll`·`commandAck`(`issuedAt`·`pickedUpAt`·`executedAt`·`reportedAt`)·`ringLog`로 확인.
- **재연결 시각**: 끊김 뒤 첫 `GET /next` 성공(`markHttpOk`)·`NETWORK_ONLINE` 링 기록 시각.
- **watchdog**: `HUNG`/`RECOVERED`/`reload`/`recreate` 상태·시각.
- **배터리 최적화**: OS 절전(Doze·앱 대기) 예외 여부·제한 상태.
- **화면 꺼짐 / 최소 밝기 / OLED**: `screenAwake`·`keepScreenOn`·`brightnessApplied`·`dimScreen`·`blackOverlay` 값.
- **앱 전면 + OLED 블랙 오버레이 6시간 초과 행**: 앱 화면이 항상 앞에 있고 OLED `BLACK_OVERLAY`를 켠 상태에서 재생 위장(`mediaPlayback` 재분류) 없이 `dataSync` 누적 6시간을 넘겨 폴링이 유지되는지, `onTimeout`이 오면 정리·사용자 알림·`stopSelf`가 되는지, 앱을 앞으로 가져오면 한도가 초기화되는지 기록한다. 실기기 확인 전까지 **`미확인`**이다.

## 3. `upload_file` 첨부 체크리스트 — `Uri.fromFile` + `allowFileAccess=false`

세부 절차·명령 예시·전체 기기 매트릭스는 [`AI/CHECKLIST-upload.md`](CHECKLIST-upload.md)에 있다.
실기기에서 최소한 아래를 확인한다(상태는 실측 전까지 **미확인**).

| 항목 | 확인 내용 | 상태 |
| --- | --- | --- |
| 업로드 왕복 | `POST /upload` → `upload_file` → `GET /file/:id`(단발 소비) → `onShowFileChooser` → 결과 `{ file_id, filename, mime, size, attached:true }` | **미확인** |
| `v0.8.3 upload_file` 실기기 성공 | `v0.8.3` 실제 터치 트리거(`fileChooserTapScript` + `dispatchPointTap`)로 12-24 실패했던 같은 페이지에서 선택기가 열려 첨부·저장까지 성공하는지 | **미확인** |
| `Uri.fromFile` 첨부 | `allowFileAccess=false`·`allowContentAccess=false`에서 `Uri.fromFile`로 전달한 파일을 웹페이지가 실제로 읽음(이미지 미리보기·`input.files[0].name/size` 일치) | **미확인** |
| Android 8~15 | Android 8.0(26)~15(35)·구/신 WebView 버전별 첨부 성공 여부 기록 | **미확인** |
| 선택기 `null` 해제 | 대기 없는 `onShowFileChooser`·타임아웃·취소 뒤 `onReceiveValue(null)`로 해제, 다음 업로드 정상(먹통 없음) | **미확인** |
| 95초 가드 | 404 재시도(총 45초) 포함 정상 업로드가 45초 TIMEOUT 없이 95초 가드 안에 완료 | **미확인** |
| 취소·정리 | 타임아웃·서비스 중지 시 다운로드 스레드 인터럽트·장전 파일 즉시 삭제·임시 파일 60초 뒤 삭제·24시간 고아 정리 | **미확인** |
| 실패 대안 | `Uri.fromFile`이 거부되는 기기·WebView가 있으면 `FileProvider` + `content://`로 전환(권한 추가 0, `cache-path remote_upload/`) | **미확인** |

### `FileProvider` 대안 메모(필요 시)

`RemoteWebContainer.onShowFileChooser`의 `Deliver` 분기에서 `Uri.fromFile(...)` 대신
`FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", File(pending.path))`를 넘긴다.
`AndroidManifest.xml`에 `androidx.core.content.FileProvider`(`authorities="${applicationId}.fileprovider"`,
`exported="false"`, `grantUriPermissions="true"`, `@xml/file_paths`로 `cache-path name="remote_upload" path="remote_upload/"`만 노출)
를 추가한다 — 저장소 권한은 여전히 0종이고 권한 7종 유지. 상세 코드 조각은 [`AI/CHECKLIST-upload.md`](CHECKLIST-upload.md) §4.

## 4. 검수 결과 요약 (실기기 후 기입)

| 날짜 | 기기·Android | WebView | 14항목 통과 수 | 실패·미확인 항목 | 메모 |
| --- | --- | --- | --- | --- | --- |
|  |  |  |  |  |  |
