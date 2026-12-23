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
                                                         (동적 폴링: 작업 중·유예 30초 0.75초 / 유휴 7초 / 대기 30초)
```

- **인바운드 포트 개방 없음**: 앱이 주기적으로 Worker에 폴링하고 명령을 가져가는 구조라 NAT·통신사 망 뒤에서도 그대로 동작합니다. Termux·터널 설치가 필요 없습니다.
- **속도·KV 절약(v0.6.0)**: ① **`batch` 명령** — `open`·`wait`·`click`·`type`·`scroll`·`eval`·`state` 등 여러 스텝을 폰 안에서 순차 실행하고, 스텝별 결과(`index`·`type`·`ok`·`durationMs`·`value`·`error`)를 **단일 JSON 배열**로 `POST /result` 1회에 돌려줍니다. `stopOnError` 기본 `true`, 전체 타임아웃은 최대 30초(`30_000ms`)로 클램프합니다. ② **동적 폴링** — 명령 실행 중이거나 마지막 명령 완료 뒤 **30초 유예 창(`activeUntil`)** 안에는 0.75초, 유휴에는 7초, 저전력 대기(`sleep`·`standby`)에는 30초 간격으로 확인합니다. ③ **경량 모드** — `blockNetworkImage`(`light_mode` 명령·설정 체크박스, 기본 OFF)로 이미지 로딩을 막고, 캡차·이미지 요소 때문에 탐지/클릭이 실패하면 **자동으로 이미지 로딩을 되살리고 페이지를 다시 읽거나 그 스텝을 한 번 재시도**합니다(`[Muse]` 제안 폴백). `KEEP_SCREEN_ON`은 창 플래그와 WebView 양쪽에 걸고, 해제·종료 시 밝기를 `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 정확히 원복합니다. ④ **Worker KV 최적화** — `KV.list` 0회(단일 키 `queue` get), 결과 읽기는 메모리+Cache API에 300초 캐시, 같은 결과 재전송은 해시 비교로 `put` 생략 — 아래 “KV 연산 수” 참고.
- **무인 생존성·정확한 탭(v0.7.0 PR A — Android)** ① **최저 밝기·슬립 버그 수정 + OLED `BLACK_OVERLAY`** — 12-22 실기기 피드백("최저밝기랑 슬립 모두 안 됨")의 원인은 두 가지였습니다. (a) 화면 설정 저장 후 스냅샷을 즉시 맞추지 않아 다음 1초 폴링 틱의 동기화가 사람이 바꾼 체크박스와 최저 밝기를 되돌렸고(원격 `sleep` 뒤엔 `screenAwake=false`가 고정), (b) `sleep`은 `FLAG_KEEP_SCREEN_ON`만 놓았기 때문에 충전 중(Stay awake)·긴 화면 꺼짐 시간의 공기계에서는 화면이 그대로 켜져 아무 변화가 없었습니다. 이제 화면 설정은 상태 스냅샷과 한 값으로 움직이고, `onResume`·`onWindowFocusChanged`마다 밝기 override를 다시 적용하며, `onStop`·`onDestroy`에서 `-1f`로 정확히 원복합니다. 밝기 값은 `0.004f~0.01f` 안전 최저값만 씁니다(`0f`는 기기·OS에 따라 꺼짐/무시로 처리될 수 있음). `sleep`·`oled`·설정 체크박스는 **Activity 내부 최상위 검정 뷰(`#000000`)로 화면을 덮는 `BLACK_OVERLAY`**(=`visibilityState=visible` 유지, `SYSTEM_ALERT_WINDOW` 없음, 권한 추가 0종)를 켜며, 덮개를 탭/롱프레스하거나 원격 `wake`로 즉시 해제합니다. 토큰 저장소가 Keystore를 못 써 메모리 폴백이면 화면·`state`에 `secretBackend="memory"` 경고를 띄웁니다. ② **명령 엔진 분리·`commandId` ACK** — 폴링(`RelayPoller`의 네이티브 스레드)은 WebView·JS와 무관하게 계속 돌고, 명령 타임아웃은 전용 데몬 스레드 + poller 안전 타임아웃(45초)으로 확정합니다. `QUEUED → RECEIVED → RUNNING → SUCCEEDED/FAILED/TIMEOUT/CANCELLED/EXPIRED` 상태를 로컬에서만 기록하고(전이마다 Worker 쓰기 0), 최종 결과는 `POST /result` 1회로 타임라인 4필드(`issuedAt`·`pickedUpAt`·`executedAt`·`reportedAt`)와 함께 보고합니다. 같은 `commandId` 재배달은 다시 실행하지 않고, `expiresAt`이 지난 명령은 실행하지 않고 `EXPIRED`로 보고합니다. `GET /next`·`POST /result`에는 선택 기기 상태 힌트(`process`·`poll`·`webview`·`screen`·`mode`)를 실어 Worker `/status`가 생존을 판별하게 돕습니다. ③ **WebView watchdog** — 15초마다 JS ping(5초 제한) → 무응답이면 `HUNG` 기록 후 `reload` 1회 → 그래도 안 되면 `recreate` 1회 → 안 되면 cooldown(60초) 뒤 다시 확인(`HUNG → RECOVERED` 기록, 무한 대기·재생성 금지). 렌더러 프로세스가 죽으면(`onRenderProcessGone`에서 `true`) 안전하게 파괴·재생성해 마지막 주소로 복구하고, JS `alert`/`confirm`/`prompt`는 자동 취소하며 종류만 로그에 남깁니다. `state`는 타임아웃 시 실패 대신 fallback(`webview="HUNG"`·`timedOut=true` + viewport 메타데이터)을 돌려줍니다. ④ **실제 좌표 탭 통일** — `click`(selector·x/y)과 `tap_selector`가 같은 경로로 통일됩니다: `scrollIntoView({block:'center',inline:'center',behavior:'instant'})` → `elementFromPoint` 가림 검증(실패는 표준 reason `not_found`/`obscured_by`/`in_iframe`/`offscreen`/`not_visible`) → 단일 중앙 좌표 모듈(`geometry/Viewport.kt` — `CSS`/`WEBVIEW`/`SCREEN`, `WebView.getScale()`·인셋·`ViewportCache` 공유) → 네이티브 `MotionEvent`(`InputDevice.SOURCE_TOUCHSCREEN`, `ACTION_DOWN` → 50ms → `ACTION_UP`, `ACTION_CANCEL` 방어, `recycle()`). `BLACK_OVERLAY` 표시 중에도 WebView는 `VISIBLE`이라 직접 `dispatchTouchEvent()`로 전달됩니다. `state` 응답에는 `viewport`(CSS px)·`screen`(물리 px)·`dpr`·`scrollX`·`scrollY`가 기본으로 들어갑니다.
- **무인 안정화(v0.7.1)**: ① **Batch 완료 상태머신** — `IDLE → RUNNING → VERIFYING → COMPLETED / COMPLETED_WITH_ERRORS`, 일시 실패 재시도는 `PAUSED → RESUMING → RUNNING`, 중단·검증 실패는 `FAILED`, 완료 뒤 자동 덮개는 `OLED_ON`. 마지막 tap 성공만으로 완료 처리하지 않고 *예정 스텝 수 = 완료+실패+건너뜀*, 대기 재시도 0, 결과 검증 완료를 확인하며, `FAILED`·`PAUSED`에서는 절대 자동 `oled:true`를 켜지 않는다. 요약은 `POST /result`의 선택 최상위 필드 `batch`로 실린다(기존 `data` 배열 계약 유지). ② **OLED idempotency** — `oled:true`는 목표 상태 `BLACK_OVERLAY`로 만드는 idempotent 연산(이미 그 상태면 `idempotent:true`·`alreadyInState:true`로 성공, UI 재조작 없음). ③ **BLACK_OVERLAY 생명주기 수정** — 서비스가 멈추면 Activity가 앞에 있어도 검정 덮개를 내린다(저장값도 `onServiceStop`으로 정리 — “Service stop → Activity 표시 → 검은 화면” stale overlay 제거). 화면 상태는 `ACTIVE`·`DIMMED`·`BLACK_OVERLAY`·`SCREEN_OFF`로 따로 구분한다. ④ **명령 idempotency** — 끝난 `commandId`가 다시 내려오면 재실행하지 않고 기존 결과를 `duplicate:true`로 재전송한다(`CommandAckTracker` 상한 200 유지, 결과 본문은 항목당 32K·전체 상한 안에서만 기억). Worker `POST /cmd`도 같은 id가 이미 대기 중이면 `duplicate:true`로 한 번만 넣는다. ⑤ **명령 계약 단일화** — `contracts/commands.json` 한 파일을 Worker 테스트와 Android `CommandContractTest`가 함께 읽어, 한쪽에만 명령이 있으면 테스트가 실패한다. ⑥ **네트워크 Result Queue** — `POST /result` 일시 실패 결과를 버리지 않고 로컬 대기열(최대 200건·2M자, 비밀값 없음)에 넣어 재연결 뒤 먼저 FIFO 재전송한다. ⑦ **Watchdog 복구 백오프** — 연속 복구 1회차 즉시 · 2회차 10초 · 3회차 30초 · 4회차 2분 · 5회차 `PAUSED`(무한 recreate 금지), 5분 정상이면 counter 초기화, 렌더러 반복 crash도 같은 횟수로 센다. ⑧ **`tap_selector` 단계 세분화·클릭 검증** — `resolved→visible→enabled→in_viewport→coordinates→dispatched→verified` 단계와 `disabled` reason 추가, 탭 전후 스냅샷 비교(`url_changed`/`dom_changed`/`appeared`/`disappeared`/`state_changed`)로 실제 변화가 확인돼야 성공한다(실패 `unverified`, 끄려면 `verify:false`, 명시 기대는 `verify:{…}`, `verifyTimeoutMs` 100~5000). ⑨ **링버퍼 로그·Health 축 분리** — 최근 200개 상태를 메모리에만(민감값 제거·160자 제한, `state.ringLog`), `worker`/`android`/`webview`/`screen` 네 축을 따로 계산해 `state.health`로 싣는다(화면이 `BLACK_OVERLAY`여도 `WEBVIEW`는 `HEALTHY`일 수 있음). ⑩ **P2 최소 반영** — `TrafficStats` 세션/오늘 RX·TX와 배터리·발열 참고 등급을 `state.traffic`·`state.powerGuard`로 관찰만 한다(동작 개입·Durable Objects는 v0.8.x 후보).
- **원격 파일 업로드(v0.8.0)**: 이미지·문서 첨부가 필요한 페이지에서 원격이 파일을 보낼 수 있습니다. 원격이 `POST /upload`(Bearer)로 `{ filename, mime, data(base64) }`를 올리면 Worker가 용량(원본 **4MB** 상한, raw·base64 모두 검증)·MIME 화이트리스트(`image/jpeg`·`image/png`·`image/webp`·`application/pdf`·`text/plain`)·파일명 정제를 확인하고 128비트 랜덤 `file_id`를 발급해 **`RESULTS` KV의 임시 키 `file:<file_id>`(TTL 600초)** 에만 저장합니다(명령 큐 `queue` JSON 배열에는 파일 본문을 넣지 않아 `/next` 폴링이 커지지 않음). 이어 `upload_file`(별칭 `set_file_input`) 명령 `{ file_id, filename, mime, selector?, timeout_ms? }`을 보내면, 앱이 `GET /file/:id`(Bearer, **단발 조회 — 읽자마자 삭제**, 없거나 만료면 404)로 파일을 한 번 받아 MIME·용량·base64·`file_id`를 다시 검증하고 앱 전용 캐시 `cacheDir/remote_upload/<file_id>/<정제된 이름>`에 저장합니다(저장소 권한 0 — 앱 캐시만). KV 최종일관성으로 404가 나면 앱이 **1·2·4·8·10·10·10초(총 45초, 최대 8회, 다운로드 상한 60초)** 백오프로 다시 확인하고, Worker `consumeFile`은 첫 `kvGet`이 `null`이거나 예외가 나면 claim을 풀어 다음 조회가 다시 KV를 읽게 합니다(성공 뒤에는 claim을 남겨 같은 아이솔레이트 재조회를 KV 0회로 404). `WebChromeClient.onShowFileChooser`에서 대기 중인 업로드가 있으면 `ValueCallback<Array<Uri>>`를 `Uri.fromFile`로 즉시 채우고, 없거나 실패·취소·시간 초과면 **반드시 `onReceiveValue(null)`로 해제**해 WebView 파일 선택기가 먹통이 되지 않게 합니다. JS는 `selector` 요소(`input[type=file]` 또는 숨긴 파일 입력을 여는 업로드 버튼·label)를 클릭하고, `selector`가 없으면 문서의 첫 `input[type=file]`(숨김 포함)을 클릭합니다. 임시 파일은 실패·취소·시간 초과·예외 경로에서 즉시, 전달 성공 시에는 WebView가 읽어 갈 시간을 남겨 60초 뒤 지우며, 앱 시작 시 24시간 넘은 고아 파일도 정리합니다. 파일명은 경로 구분자·제어문자·예약 문자를 없애고 정규화 경로가 임시 폴더 밖이면 거부합니다.
- **원격 파일 업로드 가드(v0.8.1)**: v0.8.0의 45초 poller 안전 가드가 정상 업로드(다운로드 상한 60초 + 파일 선택기 최대 30초 = 최대 90초)를 자르지 않도록, `CommandGuardPolicy`가 명령별 가드를 정합니다 — 일반 명령은 45초 그대로, `upload_file`·`set_file_input`은 60초+30초+여유 5초 = **95초**(Worker 기본 명령 TTL 120초 안)이고 `expiresAt`이 있으면 남은 시간을 넘지 않습니다. 타임아웃·서비스 중지 때는 `CommandRunner.cancel`로 실행기 작업을 취소해 다운로드 스레드 인터럽트·장전 파일 즉시 삭제·늦게 온 파일 선택기의 `onReceiveValue(null)` 해제를 보장합니다. `validateUploadCommandArgs`(Worker)와 `UploadFilePolicy.validateCommandArgs`(Android)는 허용되지 않은 키(특히 파일 본문 `data`)·혼합 MIME·제어문자·짝 없는 UTF-16 서로게이트·잘못된 파라미터·`size` 상한(1~4MiB)·서로 다른 `timeout_ms`/`timeoutMs`를 `400`으로 거부합니다. 실기기 첨부 검증 절차와 `FileProvider`(`content://`) 대안은 [`AI/CHECKLIST-upload.md`](AI/CHECKLIST-upload.md).
- **Foreground Service(`dataSync|mediaPlayback`) + `PARTIAL_WAKE_LOCK`**: 화면이 꺼지거나 다른 앱이 앞에 있어도 재생과 폴링이 끊기지 않습니다. 영상이 **재생 중일 때만 `mediaPlayback`** 타입으로 올리고, 일시정지·종료되면 `dataSync`로 내립니다(Android 15의 `dataSync` 하루 6시간 제한을 피하면서, 놀 때는 재생 서비스로 선언하지 않음). 재생 중에도 시스템이 `onTimeout`을 부르면 스스로 정리해 멈추고, 다시 시작하면 마지막 주소로 복구합니다.
- **백그라운드 실행 유지(v0.4.0)**: `WebView`는 Activity가 아니라 **서비스가 소유한 호스트**(applicationContext 기반)가 들고 있습니다. 화면이 사라지면(`onStop`/`onDestroy`) WebView를 파기하지 않고 서비스 호스트로 옮기기만 하며(`park`), `onPause()`·`pauseTimers()`는 어디에서도 부르지 않고 `onResume()`·`resumeTimers()`로 JS 타이머·네트워크·재생을 계속 돌립니다. `WebView.destroy()`는 **서비스가 끝날 때(`cleanup`/`onDestroy`) 한 번**뿐입니다.
- **화면 꺼짐 방지(v0.3.0)**: 서비스가 실행 중이고 앱 화면이 앞에 있을 때 `FLAG_KEEP_SCREEN_ON`으로 자동 슬립을 막고, 필요하면 **최저 밝기**(0.01)로 낮춰 번인·발열·배터리를 줄입니다. 두 토글은 기본 ON이고 설정은 화면 회전·재시작 뒤에도 유지됩니다. 중지하거나 앱을 벗어나면 플래그를 지우고 밝기를 `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 되돌려 기기 기본 절전·밝기를 덮어쓰지 않습니다.
- **원격 전원 제어(v0.4.0)**: `sleep`은 화면 꺼짐 방지를 놓고 밝기를 원복한 뒤 **저전력 대기(30초 폴링)** 로 내려갑니다. 서비스는 계속 살아 있어 외부에서 `wake`를 받을 수 있고, **완전 정지는 상주 알림의 `중지`뿐**입니다(둘을 섞지 않습니다). `wake`는 꺼짐 방지를 다시 잡고 활성(동적 0.75~7초) 폴링으로 돌아오며, `standby`/`resume`은 화면 설정을 건드리지 않고 폴링 주기만 바꿉니다. 화면 설정·모드는 저장되어 앱이 재시작돼도 유지됩니다.
- **웹 자동화 보강(v0.4.0)**: `type`(CSS selector + 글자 입력, native value setter로 React/Vue까지 인식, `input`·`change` 이벤트, 선택적 Enter·폼 submit)과 `scroll`(selector 또는 좌표)을 추가했습니다. 입력한 글자는 결과로 돌려주지 않고 **길이만** 반환합니다(비밀번호 칸 보호). 쿠키는 페이지 로드·입력·클릭 뒤 `CookieManager.flush()`로 디스크에만 기록하고 값은 읽거나 남기지 않습니다. 팝업(`window.open`·`target="_blank"`)은 사람이 닫아 줄 수 없으므로 https로 확인한 주소만 **현재 창에서** 엽니다.
- **WebView**: 데스크톱/모바일 UA 전환, 미디어 자동재생 허용, 쿠키·세션 유지(로그인 1회), 파일 접근 차단.
- **설정 화면**: 앱 안에서 자기 **릴레이 URL**(`https://…`)과 **Bearer 토큰**을 입력·교체합니다. 특정 도메인·토큰을 코드에 넣지 않아 누구의 Worker든 자기 것으로 쓸 수 있습니다. 토큰은 Android Keystore 기반 `EncryptedSharedPreferences`에만 저장하고, 화면·알림에는 `설정됨 / 미설정`만 표시합니다(원문 미노출).
- **상태 표시(v0.3.0)**: 화면에 연결 상태·URL·재생 시간·**폴링 상세**(최근 확인 시각, 연속 실패 횟수, HTTP 코드, 다음 재시도 간격)를 보여 주고, 같은 요약을 ForegroundService 알림에도 넣습니다(토큰·민감 정보 제외).
- **화면 UX(v0.4.1)**: 위쪽에 **상태 배지**(중지 / 연결 대기 / 실행 중 / 절전 / 연결 오류)와 요약 두 줄(마지막 폴링, 마지막 명령·언제)만 남기고, URL·제목·재생·릴레이·폴링 상세는 `자세히` 안에 그대로 둡니다. 웹 화면이 비어 있거나(`about:blank`) 중계 주소가 열려 검게 보일 때는 웹뷰 위에 **안내 카드**(“원격 대기 중 — 명령이 오면 여기에 페이지가 열립니다”)를 겹쳐 보여 주고, 주소 입력칸·상세 줄에서는 중계 주소를 사람이 읽을 말로 바꿉니다. 주소 줄에 `이동`·`새로고침`을 나란히 두고, 릴레이·화면 설정 패널은 실행 중이면 기본으로 접혀 웹 화면을 넓힙니다.
- **원격 토렌트(v0.5.0 PR B — 실제 다운로드)**: `torrent_add`·`torrent_status`·`torrent_pause`·`torrent_resume`·`torrent_remove` 5종으로 합법·공개 자료(공식 리눅스 ISO 마그넷 등)를 공기계에 내려받습니다. 엔진은 **`libtorrent4j 2.1.0-38`**(MIT/BSD)이며 `arm64-v8a` + `armeabi-v7a` 두 ABI를 단일 APK(약 33.5MB)에 넣습니다. **추가 권한 0종**(기존 7종 그대로), 저장은 앱 전용 외부 저장소 `getExternalFilesDir(DIRECTORY_DOWNLOADS)/torrents/<taskId>/`(권한 0, 외부 저장소가 없으면 `filesDir/torrents/`로 폴백)입니다. 활성 다운로드가 있을 때만 토렌트 전용 `PARTIAL_WAKE_LOCK`(`kkabiRemoteWeb:torrent`, 10분 타임아웃·1초 tick 갱신)을 유지하고 완료·일시정지·제거 시 즉시 해제하므로 **`sleep`(화면 꺼짐) 상태에서도 다운로드가 이어집니다**. 기본 정책은 시딩(업로드) 끔·업로드 16KiB/s 상한·완료 시 자동 일시정지, **Wi‑Fi에서만 받기(기본 ON, 설정 패널 체크박스)**, UPnP/NAT‑PMP/LSD 비활성, 동시 활성 3개·전체 10개·총 8GB·작업당 4GB·최소 여유 1GB, 서비스 재시작 시 `interrupted`로 복구(자동 재개 없음, `torrent_resume`으로만). Android 15 `dataSync` 6시간 `onTimeout`에서는 안전 일시정지 후 리줌 데이터를 저장합니다. 상세 줄(`자세히`)에 `토렌트:` 한 줄, 알림에는 활성 작업이 있을 때만 `토렌트 1개 · 42% · 1.2 MB/s` 한 줄이 붙습니다(파일 이름·URI 없음). `state` 응답에는 `torrent` 요약(`active`·`total`·`progress`·`downloadRateBps`·`uploadRateBps`·`error`)이 들어갑니다. 정책·안전 기준은 [AI/DESIGN-torrent.md](AI/DESIGN-torrent.md)에 있습니다.

## 명령 API

| 명령 | 인자 | 동작 |
| --- | --- | --- |
| `open` | `url` | WebView로 이동, `onPageFinished`(최대 15초)까지 대기 후 현재 URL·제목 반환 |
| `click` | `selector` 또는 `x`,`y`, `coordinateSpace?` | 실제 좌표 탭 — selector면 아래 `tap_selector`와 같은 경로(스크롤→가림 검증→좌표 변환→네이티브 `MotionEvent`), x/y면 `coordinateSpace`(`CSS`/`WEBVIEW`(기본)/`SCREEN`)로 변환해 탭. 결과 `{coordinateSpace:"WEBVIEW", x, y, screen, clicked}` |
| `tap_selector` | `selector`, `verify?`, `verifyTimeoutMs?` | CSS selector 요소를 뷰포트 가운데로 스크롤(`behavior:'instant'`)→ `elementFromPoint` 가림 검증 → 단일 좌표 모듈(`CSS`→`WEBVIEW`) → `InputDevice.SOURCE_TOUCHSCREEN` `ACTION_DOWN`→50ms→`ACTION_UP`을 `webView.dispatchTouchEvent()`로 전달(`MotionEvent.recycle()`). 실패는 표준 reason(`not_found`/`obscured_by`/`in_iframe`/`offscreen`/`not_visible`/`disabled`/`timeout`)을 붙인 오류. v0.7.1 — 탭 뒤 변화를 확인해 실제 클릭 성공을 검증한다: `verify` 생략/`true`면 auto(`url_changed`/`dom_changed`/`appeared`/`disappeared`/`state_changed` 중 하나), 객체 `{urlChanged?,domChanged?,appeared?,disappeared?,stateChanged?,timeoutMs?}`면 요구한 신호 모두, `false`면 검증 생략. 확인 못 하면 실패(`unverified`). 결과 `{coordinateSpace, x, y, css, screen, viewport, dpr, scrollX, scrollY, tag, text, scrolled, clicked, verified, verifySignals, stages, selector}` |
| `type` | `selector`, `text`, `submit?`, `clear?` | 칸에 글자 입력(native setter + `input`·`change`), `submit:true`면 Enter·폼 제출. 결과는 `{tag,length,submitted}` — 입력값은 반환하지 않음 |
| `scroll` | `selector` 또는 `x`,`y`, `behavior?` | 요소를 화면 가운데로(`scrollIntoView`) 또는 좌표로 문서 스크롤. 결과 `{x,y}` |
| `eval` | `js` | 페이지에서 JS 실행, 직렬화 가능한 결과 반환 |
| `state` | — | 현재 URL·title·`<video>` 상태 + **좌표 메타데이터**(기본): `viewport`(CSS px, `width`/`height`)·`screen`(물리 px)·`dpr`·`scrollX`·`scrollY` + **기기 상태** `serviceRunning`·`screenAwake`·`dimScreen`·`blackOverlay`·`brightnessApplied`·`standby`·`activityVisible`·`mode`·`pollIntervalMillis`·`activeUntil`·`lightMode`·`commandAck`(마지막 명령 id·상태·타임스탬프)·`watchdog`(`phase`/`hungCount`/`recoveredCount`…)·`secretBackend`·v0.7.1 `screenState`(`ACTIVE`/`DIMMED`/`BLACK_OVERLAY`/`SCREEN_OFF`)·`health`(`worker`/`android`/`webview`/`screen` 네 축)·`ringLog`(최근 200개, 민감값 제거)·`traffic`(세션/오늘 RX·TX)·`powerGuard`(배터리·발열 참고) + `torrent` 요약 — 파일 이름·마그넷·트래커는 없음. 페이지 프로브가 10초 안에 안 오면 실패 대신 fallback(`webview:"HUNG"`, `timedOut:true`, WebView가 아는 url/title + 캐시 viewport)을 돌려줌 |
| `screenshot` | — | WebView 영역 픽셀 캡처(`PixelCopy`, 안 되면 `Canvas` draw) → 최대 1080px → JPEG 품질 60 → base64 |
| `sleep` | `standby?`(기본 `true`) | OLED **`BLACK_OVERLAY`** ON(Activity 최상위 검정 뷰 — 화면을 끄지 않아 `visibilityState=visible` 유지) + `keepScreenOn` OFF + 밝기 최저(`0.004f`). `standby:true`면 저전력 대기(30초 폴링)로 내려가되 **서비스는 계속**. 탭/롱프레스나 `wake`로 즉시 해제 |
| `wake` | — | `BLACK_OVERLAY` OFF + 화면 꺼짐 방지 ON + 활성(동적 0.75~7초) 폴링 복귀 |
| `standby` | — | 화면 설정은 그대로, 저전력 대기(30초 폴링) |
| `resume` | — | 화면 설정은 그대로, 활성(동적 0.75~7초 폴링) |
| `oled` | `enabled?`(불리언, 기본 `true`) | `BLACK_OVERLAY`만 켜고/끔(폴링 모드·화면 꺼짐 방지 설정은 유지). 결과는 `state`와 같은 기기 상태 |
| `batch` | `steps[]`(1~30개), `stopOnError?`(기본 `true`), `timeoutMs?`(최대 30,000ms로 클램프), `autoOled?`(기본 `true`), `autoOledOnErrors?`(기본 `false`) | 여러 스텝을 폰 안에서 순차 실행. 스텝은 `{ "type": "open", "url": "https://…" }` 또는 `{ "type": "click", "args": { "selector": "#a" } }` 모양(평평한 인자·`args` 둘 다 허용). 스텝 종류: `open`·`wait`(`ms` 0~30,000)·`click`·`tap_selector`·`type`·`scroll`·`eval`·`state`·`screenshot`·`sleep`·`wake`·`standby`·`resume`·`oled`·`light_mode`(중첩 `batch`·토렌트 제외). 스텝 선택 옵션(v0.7.1): `skipIf`(이미 완료 표시 selector가 있으면 건너뛰고 skipped로 셈)·`retries`(0~3)·`retryDelayMs`(0~5000). 결과 `data`는 **단일 JSON 배열** `[{ index, type, ok, durationMs, value, error }, …]`이고 `index`는 0부터. v0.7.1 — 완료 상태머신 요약은 `POST /result` 최상위 선택 필드 `batch` `{ batchId, status, expectedCount, completedCount, failedCount, skippedCount, startedAt, completedAt, oledRequested }`로 실린다. 모든 스텝이 처리되고 검증을 통과한 `COMPLETED`(또는 `autoOledOnErrors`가 켜진 `COMPLETED_WITH_ERRORS`)일 때만 자동 `oled:true`(BLACK_OVERLAY) — `FAILED`·`PAUSED`는 켜지 않는다 |
| `light_mode` | `enabled`(true/false) | 경량 모드 토글 — `blockNetworkImage`(이미지 로딩 차단)를 켜고 끄며 설정에 저장. 결과 `{ lightMode, blockNetworkImage }` |
| `upload_file` (별칭 `set_file_input`) | `file_id`, `filename`, `mime`, `selector?`, `timeout_ms?`(1,000~30,000, 기본 15,000) | Worker에 올라간 파일(`POST /upload`에서 받은 `file_id`)을 `GET /file/:id`로 한 번 받아(4MB·MIME 화이트리스트·base64 재검증) 앱 캐시 `cacheDir/remote_upload/<file_id>/<정제된 이름>`에 저장하고, JS로 `selector` 요소(없으면 첫 `input[type=file]`, 숨김 포함)를 클릭해 `onShowFileChooser`의 `ValueCallback<Array<Uri>>`에 파일 Uri를 전달. 파일 선택기가 `timeout_ms` 안에 열리지 않거나 요소가 없거나 다른 업로드가 진행 중이면 실패하고 임시 파일을 즉시 삭제. 결과 `{ file_id, filename, mime, size, attached:true }`(본문 미반환). 파일 선택기 요청에 대기 중인 업로드가 없으면 `onReceiveValue(null)`로 해제 |
| `torrent_add` | `uri`(마그넷 또는 `https://….torrent`), `name?` | 마그넷 v1(hex 40/base32 32)·v2(`urn:btmh:1220`+64 hex) 또는 HTTPS `.torrent` URL(리다이렉트 최대 3회·https만·2MB 상한). 동시 3개·전체 10개·총 8GB·여유 1GB·Wi‑Fi 전용 기본 확인 후 추가. 결과 `{ id, duplicate, state, name?, queued }` |
| `torrent_status` | `id?` | 요약(`active`·`paused`·`completed`·`error`·`total`·`progress`·`downloadRateBps`·`uploadRateBps`·`wifiOnly`·`wifiConnected`·`freeSpaceBytes`·`storageLimitBytes`·`storage`) + `tasks[]`(`id`·`name`(정제된 표시 이름)·`state`·`progress`·속도·바이트·`paused`·`error`). **마그넷 원본·트래커·passkey 없음**, `id`를 주면 `tasks[]`가 그 작업만 담음 |
| `torrent_pause` | `id` | 일시정지(리줌 데이터 저장). 마지막 활성이면 토렌트 WakeLock 해제. 결과 `{ id, state:"paused", ...요약 }` |
| `torrent_resume` | `id` | 재개(공간·Wi‑Fi·활성 수 재확인, 재시작 뒤에는 내부 fastresume으로 이어 받음). 결과 `{ id, state, ...요약 }` |
| `torrent_remove` | `id`, `deleteFiles?`(기본 `false`) | 작업 제거 — 기본 파일 보존, `true`일 때만 canonical 경로 검증 후 작업 폴더 삭제. 결과 `{ id, removed, deletedFiles, ...요약 }` |

명령·결과는 JSON입니다: `{ "id", "cmd", "args", "ok", "data", "error", "at" }`. `/next` 응답의 명령 객체에는 선택 `issuedAt`·`pickedUpAt`·`expiresAt`·`attempt`가 더해질 수 있고, 앱은 `POST /result`에 타임라인 4필드(`issuedAt`·`pickedUpAt`·`executedAt`·`reportedAt`)와 기기 상태(`process`·`poll`·`webview`·`screen`)를 실어 보냅니다(Worker v0.7.0 PR B 계약과 하위호환).
명령은 **1회 실행**(id 재사용·재실행 방지, `commandId` ACK `QUEUED→RECEIVED→RUNNING→SUCCEEDED/FAILED/TIMEOUT/CANCELLED/EXPIRED`), `expiresAt`이 지난 명령은 실행하지 않고 `EXPIRED`로 보고, TTL 만료(명령 120초·결과 600초) 시 폐기합니다. v0.7.1 — 같은 `commandId`가 다시 내려오면 다시 실행하지 않고 기존 결과를 `duplicate:true`로 재전송하며, Worker `POST /cmd`도 같은 id가 이미 대기 중이면 `duplicate:true`를 돌려주고 큐에 한 번만 넣습니다. 결과의 선택 필드 `batch`(batch 요약)와 `duplicate`(재전송 표시)는 `parseResultInput`이 검증해 보존합니다.
대기 명령은 **최대 32건**이며, 가득 차면 `POST /cmd`가 `429 명령 큐가 가득 찼습니다`로 거부합니다(만료분은 자리에서 제외).
토렌트 명령의 `uri`는 마그넷 4096자·URL 2048자 이하, 공백·제어문자 불가, URL은 `https://`만·userinfo 불가·경로가 `.torrent`로 끝나야 하고, 작업 `id`는 `^[a-f0-9]{12}$`, `deleteFiles`는 불리언만 받습니다.
v0.8.0 `upload_file`(별칭 `set_file_input`)의 `file_id`는 `^[a-f0-9]{32}$`, `filename`은 1~255자 문자열(저장 시 경로 조각·제어문자·`< > : " | ? *`를 정제), `mime`은 위 화이트리스트만, `selector`는 2,000자 이하, `timeout_ms`(또는 `timeoutMs`)는 1,000~30,000 정수(ms)만 받습니다. v0.8.1부터는 `filename`·`selector`·`mime`의 제어문자·짝 없는 서로게이트, 혼합 MIME(`image/png, text/html`)·빈/오류 파라미터(`image/png; charset`), 선택 `size`(1~4MiB 정수) 범위 밖, 서로 다른 `timeout_ms`/`timeoutMs`, 허용 밖 키(파일 본문 `data` 포함)를 400으로 거부합니다. `upload_file`은 `batch` 스텝으로 넣을 수 없습니다(파일 선택기 콜백을 기다리는 대화형 명령).
원격 파일 업로드 API: `POST /upload` 본문 `{ filename, mime, data(base64) }` → `201 { ok, file_id, filename, mime, size, ttlSeconds, expiresAt }` (원본 4MB·base64 약 5.6MB 상한, JSON 본문 약 5.7MB 상한, 잘못된 MIME·base64는 400, 용량 초과는 413). `GET /file/:id` → `200 { ok, file_id, filename, mime, size, data(base64) }` · 읽자마자 키 삭제 · 없거나 만료·이미 소비된 파일은 `404 not_found`(+ `hint`). 첫 `kvGet`이 `null`(최종일관성 지연)·깨진 값·예외 경로에서는 claim을 풀어 재조회가 가능합니다. 둘 다 Bearer 인증이고 KV `list`는 쓰지 않습니다.
앱은 **동적 폴링**을 씁니다: 명령 실행 중 또는 마지막 명령 완료 뒤 30초 유예 창(`activeUntil`) 동안은 0.75초, 유휴에는 7초, 저전력 대기(`sleep`·`standby`)에는 30초입니다. 실패하면 3→6→12…최대 60초까지 물러섰다가 성공하면 원래 동적 규칙으로 돌아옵니다.

### KV 연산 수 (무료 플랜 기준: 읽기 100,000/일 · 쓰기 1,000/일 · 삭제 1,000/일 · `list` 1,000/일)

- **`KV.list` 0회** — 큐는 단일 키 `queue`의 배열 하나이고 `/next`는 `get`만 합니다(2026-12-16 `list` 한도 장애 이후 유지).
- **읽기(`get`)**: 고정 3초 폴링 시 활성 하루 28,800회 → 유휴 7초면 하루 **12,343회**로 약 57% 감소. 명령을 보낼 때마다 30초 유예 창이 열려 그동안은 0.75초 간격(약 40회/명령)이지만, 연달아 보내는 짧은 작업은 한 창 안에 들어갑니다. 예: 하루 100명령이면 유휴 12,343 + 유예 추가 약 3,600 ≈ **16,000회/일**(한도의 16%). 결과 `GET /result/:id`는 메모리+Cache API에 300초 캐시되어 반복 조회는 KV `get` 0회입니다.
- **쓰기(`put`)**: 명령 1건당 `POST /cmd`(큐 put) + `/next`(남은 큐 put 또는 마지막이면 delete) + `POST /result`(결과 put)로 최대 2~3회입니다. `batch`로 4스텝을 한 명령에 묶으면 명령·결과가 1건으로 줄어 **쓰기도 약 1/4**입니다. 예: 하루 100 batch(큐가 매번 비워지는 흐름) ≈ enqueue put 100 + 결과 put 100 + pop delete 100 → **put 200회/일**(한도의 20%, delete 100회). 같은 결과를 다시 받으면 해시 비교로 `put`을 건너뜁니다. 하트비트·상태 갱신은 KV에 쓰지 않으며 `/health`는 저장소를 읽지 않습니다.
- **원격 파일 업로드(v0.8.0)**: 업로드 1건 = `POST /upload` put 1(파일 키 `file:<id>`, TTL 600초) + `GET /file/:id` get 1 + delete 1(단발 소비·만료 정리). 명령은 기존처럼 `POST /cmd` put·`/next` pop(put 또는 delete)에 `file_id`만 한 줄로 들어가므로 큐 크기·폴링 비용은 거의 늘지 않고 `list`는 0회입니다.
- 참고: 유예 창·간격 상수는 `app/src/main/java/com/kkabi/remoteweb/state/DynamicPollPolicy.kt`(0.75초/7초/30초/30초)와 `worker/src/store.ts`(`RESULT_CACHE_TTL_SECONDS=300`)에 있습니다.

### 실측 한계 (2026-12-22 주민균 님 측 `v0.7.0` 실기기 테스트)

- **동작 확인**: `tap_selector` 요소 20건 연속 클릭(스크롤·가림 검증·실좌표 탭) 정상 성공. `oled {"enabled": true}` → `ok:true`, `blackOverlay:true`, `lightMode:true`, `dimScreen:true`, `brightnessApplied:0.004`, `activityVisible:true`, `screenAwake:true`, `pollIntervalMillis:750`, `watchdog.phase:"OK"`.
- **`GET /status` isolate 분산(안 A 유지)**: `GET /status`는 `isolate_memory` 관측이라 Cloudflare edge/isolate 분산으로 `/next`를 처리한 isolate와 `/status`를 조회한 isolate가 다를 수 있다. 실측에서 기기가 정상인데도 `observed:false` / `health:"OFFLINE"` / `screen:"UNKNOWN"`(스테일 `queueLen:2`)으로 응답했다. **v0.7.1에서도 안 A(KV + isolate-memory, KV write 0회)를 유지**하며, `/status` 응답에 `volatile:true`·`observationSource:"isolate_memory"`·`observationNote`로 휘발성을 명시한다. 이 실측은 v0.8.x에서 **SQLite Durable Objects(안 B)** 전환을 검토하는 근거다(정확한 기기 상태는 지금도 `state` 명령으로 확인).
- **KV 최종일관성 실측**: 명령→실행 약 **9초**, **결과 KV 반영 45~105초** 지연. 연속 3건 배치 투입 시 뒤 2건 결과가 아직 안 보여 누락처럼 보이고 재실행이 발생할 수 있다. 그래서 v0.7.1은 ① 같은 `commandId`로 재전송하면 재실행 없이 기존 결과를 `duplicate:true`로 재전송(§명령 idempotency), ② 일시 실패 결과를 버리지 않는 `ResultQueue`, ③ 마지막 tap만으로 완료하지 않는 Batch 완료 상태머신(검증·타임아웃·재시도)을 둔다. **소비자(원격) 규칙**: 결과가 안 보여도 새 id로 같은 명령을 다시 보내지 말고(새 id는 중복 실행이 된다), `GET /result/:id`를 같은 id로 최대 약 120초(실측 상한 105초 + 여유)까지 다시 조회하거나 같은 `commandId`로 `POST /cmd`를 재시도한다.

### `sleep`과 완전 정지는 다릅니다

| 상태 | 폴링 | WebView·락 | 외부 `wake` 수신 |
| --- | --- | --- | --- |
| 활성(`ACTIVE`) | 동적 — 작업 중·유예 창 30초 0.75초 / 유휴 7초 | 유지 | 가능 |
| 슬립·저전력 대기(`sleep`/`standby`) | 30초 | 유지 | **가능** |
| 완전 정지(알림 `중지`) | 없음 | `destroy()`·`release()` | 불가(다시 시작해야 함) |

슬립(`sleep`)은 화면만 끄고 **토렌트 다운로드는 멈추지 않습니다**. 활성 토렌트가 있으면 토렌트 전용
`PARTIAL_WAKE_LOCK`과 `WifiLock`을 유지해 계속 받고, 완료·일시정지·제거로 활성 작업이 없어지면
토렌트 락을 즉시 해제합니다. 다운로드까지 멈추려면 `torrent_pause`를 함께 보내세요.

작업이 끝난 뒤 공기계가 스스로 잠들게 하려면 보수교육 마지막에 `sleep`을 보내면 됩니다. `sleep`은 화면을 끄는 대신
**Activity 최상위 검정 뷰(`BLACK_OVERLAY`)로 화면을 덮어 즉시 어두워지고**(`visibilityState=visible` 유지 — 목록 로딩·시험 답안 POST가 계속 나갑니다),
탭/롱프레스하거나 `wake`를 보내면 즉시 해제됩니다. 그 뒤에도 폴링은 살아 있어 `wake`로 다시 깨울 수 있습니다.

Worker 엔드포인트와 배포 절차는 [worker/README.md](worker/README.md)에 정리되어 있습니다.

## 보안 원칙 (필수)

1. **Bearer 토큰 인증** — 모든 Worker 엔드포인트는 `Authorization: Bearer <token>`을 요구합니다. 토큰은 Worker secret(`wrangler secret put`)과 앱의 `EncryptedSharedPreferences`에만 있고, **저장소에 절대 커밋하지 않습니다**(`.dev.vars`, `local.properties`, keystore는 `.gitignore`). 앱 화면·알림·로그에는 토큰 원문을 표시하지 않고 `설정됨 / 미설정`과 마스킹된 길이만 보여 줍니다.
   - **상주 알림에는 URL·페이지 내용·토큰을 넣지 않습니다** — 재생 상태와 모드, 폴링 시각·횟수·HTTP 코드만 표시합니다(잠금화면 노출 방지). URL은 앱 화면에서만 확인합니다.
   - **토렌트 민감 정보 미노출** — 마그넷의 `tr=`에 들어갈 수 있는 트래커 passkey를 포함해 원본 마그넷·URL·트래커 주소는 `tasks.json`·리줌 데이터 밖의 로그·알림·결과 JSON·`state` 요약 어디에도 남기지 않습니다(`torrent_status.tasks[].name`에는 정제된 표시 이름이 들어가며 원본 마그넷·트래커·passkey는 없습니다). 표시·기록은 `TorrentPolicy.redactUri`/`sanitizeError`/`logLine`이 마스킹하며 단위 테스트(`TorrentPrivacyTest`, `TorrentManagerTest`)로 확인합니다. 리줌 데이터(`fastresume`)는 앱 내부 `filesDir/torrents/session/`에만 둡니다.
   - `type`에 넣는 글자는 `JSONObject.quote` 규칙으로 이스케이프해 JS 문자열로만 들어가고, 결과로는 길이만 돌려줍니다. 쿠키는 `CookieManager.flush()`로 디스크에 쓰기만 하고 값은 응답·로그에 남기지 않습니다.
   - **업로드 임시 파일(v0.8.0)** — `POST /upload` 파일은 `RESULTS` KV의 `file:<file_id>`에만 TTL 600초로 두고 `GET /file/:id`가 읽자마자 삭제합니다. 앱은 앱 전용 캐시(`cacheDir/remote_upload/<file_id>/<정제된 이름>`)에만 잠시 저장하고 전달 성공 60초 뒤(실패·취소·시간 초과 시 즉시) 지우며 앱 시작 시 24시간 넘은 고아 파일을 정리합니다. 저장소 권한은 추가하지 않았고(기존 7종 유지), 파일명은 경로 탈출·제어문자·예약 문자를 정제하며, 다운로드 응답도 MIME 화이트리스트·용량(4MB)·base64·`file_id`를 앱에서 다시 검증합니다. 파일 본문은 중계 결과·로그·알림에 넣지 않습니다.
2. **접근성 서비스(AccessibilityService) 미사용** — 조작은 앱 내부 WebView 안에서만 합니다. 위험 권한이 없어 Play 프로텍트·보안 앱 차단 위험이 없습니다.
3. **HTTPS 전용** — cleartext 트래픽 금지, WebView `setAllowFileAccess(false)`·`setAllowContentAccess(false)`, `addJavascriptInterface` 노출 금지(명령 실행은 앱 내부 큐에서만).
4. **레이트 리밋·실패 처리** — 잘못된 토큰은 401(비교는 해시 후 고정 시간), 연속 실패는 지수 백오프. 토큰 재발급 절차를 문서화합니다([worker/README.md](worker/README.md)).
5. **화면 캡처 범위** — MediaProjection 없이 WebView 영역만 캡처합니다. 설정에서 `screenshot` 명령을 막을 수 있고, 비밀번호 입력에 포커스가 있으면 자동으로 거부합니다. 캡처가 비어 있으면 보내지 않고 실패로 돌려줍니다.
6. **매 빌드 전 RAM 누수 점검 필수** — `WebView.destroy()`·`stopSelf()` 경로 확인, 10회 열고 닫은 뒤 `adb shell dumpsys meminfo` 비교, debug 빌드 LeakCanary. 통과하지 못한 빌드는 APK로 전달하지 않습니다.
   - 서비스는 **Activity·Window 참조를 필드로 갖지 않습니다**(`applicationContext`만 사용, 화면 여부는 boolean). `PARTIAL_WAKE_LOCK`은 항상 **타임아웃을 걸어** 잡고, `onDestroy`·`cleanup`에서 `release()`합니다.
   - v0.7.0: watchdog `HandlerThread`는 `cleanup`/`onDestroy`에서 `quitSafely`, 컨테이너 관찰자 람다·`commandAckTracker`(상한 200)·`ViewportCache` 값만 유지(Activity 뷰 참조 없음), `BLACK_OVERLAY` 뷰는 Activity 콘텐츠의 자식으로 Activity와 함께 소멸(`onDestroy`에서 참조 null), `MotionEvent`·`Bitmap`은 `finally`에서 해제합니다.

## 기술 스택

- Android: Kotlin, minSdk 26 / targetSdk 35, AGP 8.7.x, Gradle 8.9
- 모듈: `app/` (Android), `worker/` (Cloudflare Worker, Wrangler), `contracts/commands.json` (Android↔Worker 명령 계약 단일 스펙)
- 토렌트 엔진: `org.libtorrent4j:libtorrent4j:2.1.0-38` + `libtorrent4j-android-arm64`·`libtorrent4j-android-arm` (MIT/BSD, `abiFilters = arm64-v8a, armeabi-v7a`, `.so` 무압축·16KB 정렬 저장)
- APK: `main` 푸시·PR에서 GitHub Actions(`.github/workflows/ci.yml`)가 단위 테스트·`assembleDebug`·Worker 검사를 돌리고 APK를 아티팩트(`kkabi-remote-web-v{versionName}`)로 올립니다. 고정 서명 키를 Secrets(`KEYSTORE_BASE64`·`KEYSTORE_PASSWORD`·`KEY_ALIAS`·`KEY_PASSWORD`)에 넣으면 release APK도 그 키로 서명해 SHA-256과 함께 올립니다(없으면 debug 서명으로 폴백)

## 역할 분담

확정된 분담입니다(2026-12-16). 코드 작성·수정은 까바·주민균 님 양측 전담, 그 밖의 AI는 기술 자료 수급과 의견 제시·전달을 맡습니다.

| 파트 | 담당 | 내용 |
| --- | --- | --- |
| 코드 작성·수정(전담) | 까바(`@narcion-spec`)·주민균 님(`@joomingyun7`) 및 양측 피클 | Android 골격, WebView·Service·WakeLock, Worker 릴레이, 명령 API, CI |
| 검수·병합·APK | 까비(주민균 님 측 피클) | PR 검토, RAM 누수·권한 점검, `main` 병합, 최종 APK 전달 |
| 기술 자료 수급·의견 제시 | 그 밖의 참여 AI | 문서·레퍼런스 조사, 설계 의견, 주민균 님 측 전달(코드 직접 수정 없음) |

세부 마일스톤과 진행 체크리스트는 [AI/TASKS.md](AI/TASKS.md)에 있습니다.
