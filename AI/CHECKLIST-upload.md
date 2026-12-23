# AI/CHECKLIST-upload — `upload_file` 실기기 첨부 검증 체크리스트 (v0.8.3)

실기기에서 **`upload_file` → `onShowFileChooser` → `Uri.fromFile`** 첨부가 Android 8~15·WebView 버전별로
정상 동작하는지 까비 검수 단계에서 확인하기 위한 체크리스트다. 코드 변경(가능하면 기기·WebView별 결과)은
이 문서 하단 기록표와 `AI/CHANGELOG.md`에 남긴다.

- 대상: `com.kkabi.remoteweb` **v0.8.3 (`versionCode 13`)** — v0.8.0~0.8.2의 JS `el.click()` 트리거를 **실제 터치**(`dispatchPointTap`)로 교체
- 관련 코드: `relay/WebCommandRunner.kt`(`uploadFile`·`triggerFileChooserByTap`·`fallbackFileChooserClick`·`CommandGuardPolicy`), `relay/WebScripts.kt`(`fileChooserTapScript`), `relay/FileChooserTriggerPlan.kt`, `relay/UploadFilePolicy.kt`, `relay/UploadFileDownloader.kt`, `web/FileUploadController.kt`, `web/RemoteWebContainer.kt`(`onShowFileChooser`)
- 전제: 릴레이 URL·Bearer 토큰 설정 완료, `WebView.settings.allowFileAccess = false`·`allowContentAccess = false`,
  앱 권한 7종(저장소 권한 0) 그대로.

## 1. 매 실행 전 준비 (원격에서)

1. `POST /upload`(Bearer)로 `{ filename, mime, data(base64) }` 전송 → `201 { file_id, filename, mime, size, … }`.
   - 허용 MIME: `image/jpeg`·`image/png`·`image/webp`·`application/pdf`·`text/plain`, 원본 4MiB 이하.
2. `POST /cmd`로 `upload_file` 명령 전송:
   `{ file_id, filename, mime, selector?, timeout_ms? }` (별칭 `set_file_input`, `timeout_ms` 1,000~30,000·기본 15,000).
   - `selector`는 `input[type=file]` 또는 그 입력을 여는 업로드 버튼·label. 생략하면 첫 `input[type=file]`.
3. `GET /result/:id`로 결과 확인 — 성공은 `ok:true`, `data:{ file_id, filename, mime, size, attached:true }`.
   결과 `data`에 파일 본문·토큰이 없어야 한다.

테스트 페이지 예시(로컬 HTML을 `open`으로 열거나 릴레이하는 HTTPS 페이지):

```html
<input id="file-input" type="file" accept="image/*,application/pdf,text/plain">
<img id="preview">
<script>
  document.getElementById('file-input').addEventListener('change', (e) => {
    const f = e.target.files[0];
    window.__uploaded = f ? { name: f.name, size: f.size, type: f.type } : null;
    if (f && f.type.startsWith('image/')) document.getElementById('preview').src = URL.createObjectURL(f);
  });
</script>
```

## 2. 기기·버전 매트릭스

Android 버전마다 최소 1대, 가능하면 WebView 버전을 함께 기록한다.

| Android | API | 확인 항목 | 결과 |
| --- | --- | --- | --- |
| 8.0 / 8.1 | 26 / 27 | `Uri.fromFile` 첨부·`onReceiveValue(null)` 해제 | [ ] |
| 9 | 28 | 위와 같음(저장소 권한 없이 캐시 파일 읽기) | [ ] |
| 10 | 29 | 위와 같음(Scoped Storage — 앱 캐시는 영향 없음 확인) | [ ] |
| 11 | 30 | 위와 같음 | [ ] |
| 12 | 31 | 위와 같음 | [ ] |
| 13 | 33 | 위와 같음 | [ ] |
| 14 | 34 | 위와 같음(FGS·백그라운드에서 첨부) | [ ] |
| 15 | 35 | 위와 같음(16KB 페이지·엣지 투 엣지) | [ ] |

WebView 버전 확인(ADB): `adb shell dumpsys package com.google.android.webview | grep versionName`
(제조사 WebView면 패키지명이 다를 수 있음 — Chrome·삼성 인터넷 WebView 등 기록).
WebView는 Android 버전과 독립적으로 업데이트되므로 **구버전 WebView(예: 100대)·최신 WebView**를 각각 한 번씩 본다.

## 3. 공통 확인 절차 (기기마다)

- [ ] **왕복 성공**: `POST /upload` → `POST /cmd upload_file` → `GET /file/:id`(단발 소비) → `onShowFileChooser` →
      `result ok:true, attached:true`. 페이지 JS에서 `f.name`·`f.size`·`f.type`이 명령과 같게 보임.
- [ ] **실제 터치 트리거(v0.8.3)**: 보이는 `<input type="file">`을 `selector` 없이(첫 입력) 또는 `selector`로 지정해
      `upload_file` → `fileChooserTapScript`가 뷰포트 가운데로 스크롤한 CSS 좌표를 `dispatchPointTap`(`MotionEvent` DOWN→50ms→UP)으로
      누르고 `onShowFileChooser`가 열림 → `attached:true`. (v0.8.0~0.8.2의 JS `el.click()`은 user activation이 없어
      선택기가 열리지 않았음 — 2026-12-24 실기기 기록 참고.)
- [ ] **숨겨진 입력 + label(v0.8.3)**: `<input type="file" hidden>` + `<label for="…">` — `selector`가 입력이어도·없어도
      연결된 label을 대신 눌러 선택기가 열림. 보이는 입력도 label도 없으면 표준 reason `not_visible` 뒤 옛 JS `el.click()`
      폴백을 시도하며(대개 `timeout_ms` 뒤 실패), 이때는 업로드 버튼을 `selector`로 지정하면 열림.
- [ ] **트리거 실패 reason(v0.8.3)**: 없는 selector(`not_found`)·`iframe` 안(`in_iframe`)·숨김(`not_visible`)·비활성(`disabled`)·
      다른 요소가 덮음(`obscured_by` + `coveredBy`)·뷰포트 밖(`offscreen`)은 즉시 실패로 닫히고 임시 파일이 삭제됨.
- [ ] **이미지 미리보기**: `image/png`·`image/jpeg` 첨부 시 페이지 `<img>`가 실제로 그려짐(`file://` Uri를
      WebView가 읽었는지 확인 — `allowFileAccess=false` 상태에서 가장 중요한 항목).
- [ ] **PDF·텍스트**: `application/pdf`·`text/plain`도 사이트 업로드(또는 JS 읽기)가 됨.
- [ ] **숨김 입력·버튼 selector**: `<input type="file" hidden>` + `<label>`/버튼을 `selector`로 지정해도 선택기가 열림.
- [ ] **임시 파일 위치·삭제**: 전달 직후 `cache/remote_upload/<file_id>/<정제된 이름>`에 있고,
      성공 결과 뒤 약 60초(`TEMP_DELETE_DELAY_MS`) 지나면 사라짐(빈 `<file_id>` 폴더도 삭제).
      확인: 디버그 빌드 `adb shell run-as com.kkabi.remoteweb ls -R cache/remote_upload`(릴리스는 앱 로그·상태로).
- [ ] **장전 없음(null 해제)**: `upload_file` 없이 페이지의 파일 선택기를 직접 눌러도
      `onShowFileChooser`가 `onReceiveValue(null)`로 즉시 해제되고 로그에 "자동 취소"가 남음.
      곧바로 다음 `upload_file`도 정상 동작(선택기 먹통 없음).
- [ ] **선택기 미개방 타임아웃**: selector를 없는 요소로 보내 `timeout_ms`(예: 3,000ms) 뒤 실패 →
      결과 `ok:false`(`시간 초과: …ms 안에 파일 선택기가 열리지 않았습니다`), 임시 파일 즉시 삭제,
      늦게 열린 선택기는 `null`로 해제, 다음 업로드 정상.
- [ ] **Busy**: 업로드 장전 중 두 번째 `upload_file` → `ok:false`("다른 파일 업로드가 진행 중입니다"),
      새 파일은 저장되지 않음.
- [ ] **45초 가드 충돌 없음(v0.8.1)**: 업로드 다운로드가 오래 걸려도(404 재시도 1·2·4·8·10·10·10초 = 45초 포함)
      poller가 45초에 TIMEOUT을 내지 않고, 업로드 가드 **95초** 안에 정상 결과가 온다.
      (정상 다운로드 60초 상한 + 선택기 최대 30초 = 최대 90초.)
- [ ] **다운로드 실패 경로**: 존재하지 않는/이미 소비된 `file_id` → 404, 앱은 8회(총 45초) 재시도 뒤
      `ok:false`(파일을 찾지 못했습니다…), 60초가 넘으면 "파일 내려받기 시간 초과", 그 사이 poller는 계속 다른 폴링을 이어감.
- [ ] **poller 취소 경로(v0.8.1)**: 다운로드 중/선택기 대기 중 서비스 중지 또는 강제 타임아웃 →
      다운로드 스레드 인터럽트·임시 파일 즉시 삭제·장전 해제, 재시작 뒤 다음 업로드 정상.
- [ ] **교착 없음**: 위 실패 경로들을 연달아 실행한 뒤에도 WebView 페이지의 파일 입력이 계속 동작.
- [ ] **비밀값 미노출**: 결과·화면·알림·로그에 토큰·파일 본문이 없음.

## 4. 실패 시 대안 메모 — `FileProvider` + `content://`

`Uri.fromFile(File(pending.path))`로 충분한지 실기기에서 먼저 확인한다. 특정 Android/WebView에서
`file://` Uri를 거부하거나(`onReceiveValue`는 호출됐는데 페이지가 파일을 못 읽음·빈 파일·`file://` 로드 오류)
첨부가 안 되면 아래 대안으로 전환한다.

1. **매니페스트 provider** (`AndroidManifest.xml`, 권한 추가 아님):
   ```xml
   <provider
       android:name="androidx.core.content.FileProvider"
       android:authorities="${applicationId}.fileprovider"
       android:exported="false"
       android:grantUriPermissions="true">
       <meta-data
           android:name="android.support.FILE_PROVIDER_PATHS"
           android:resource="@xml/file_paths" />
   </provider>
   ```
   `androidx.core:core-ktx`(이미 의존성 있음)의 `FileProvider`를 쓴다 — 새 라이브러리·저장소 권한 불필요.

2. **공유 경로 XML** (`app/src/main/res/xml/file_paths.xml`):
   ```xml
   <?xml version="1.0" encoding="utf-8"?>
   <paths>
       <cache-path name="remote_upload" path="remote_upload/" />
   </paths>
   ```
   `remote_upload/` 하위만 노출하고, 기존 `stageFile` 경로(`cacheDir/remote_upload/<file_id>/<파일명>`)와
   `isInside` 경로 검사를 그대로 유지한다.

3. **전달 코드** (`RemoteWebContainer.onShowFileChooser`의 `Deliver` 분기만 교체):
   ```kotlin
   val context = appContext ?: return false
   val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", File(pending.path))
   val delivered = runCatching { callback.onReceiveValue(arrayOf(uri)) }.isSuccess
   ```
   `onShowFileChooser`의 `ValueCallback`은 앱 프로세스 WebView가 ContentResolver로 읽으므로 별도
   `FLAG_GRANT_READ_URI_PERMISSION` 인텐트는 필요 없다. `allowFileAccess=false`·`allowContentAccess=false`는 그대로 둔다.

4. **검증**: 3항의 공통 절차를 다시 돌린다. `file_paths.xml`이 `cache-path`만 노출하는지, provider가
   `exported=false`인지, 임시 파일 삭제(성공 60초 뒤·실패 즉시)가 그대로인지 확인한다. 전환하면
   `AI/CHANGELOG.md`에 "구 `Uri.fromFile`은 ○○ 기기에서 실패 → `FileProvider` 전환"처럼 근거를 남긴다.

다른 실패 원인 메모:

- **선택기가 안 열림**: v0.8.3부터는 실제 터치(`dispatchPointTap`)로 열기 때문에 JS `el.click()`의 user activation 제약을
  피한다. 그래도 안 열리면 ① 입력이 `iframe` 안에 있는지, ② 보이지 않는 입력인데 연결된 label도 없어 JS 클릭 폴백으로
  떨어졌는지(업로드 버튼을 `selector`로 지정하거나 입력을 보이게), ③ 요소가 다른 레이어에 가려지는지(`obscured_by`·
  `coveredBy` 확인), ④ `result`의 실패 사유(`not_visible`/`offscreen`/`disabled` 등)를 먼저 본다. 원격이 먼저 모달을 연 뒤
  명령을 보내는 순서도 유지한다.
- **파일 선택기 요청이 왔는데 전달 실패**: v0.8.3 `FileProvider`+`content://` 전환은 위 §4 후보 그대로다.
- **사이트가 파일을 거부**: `<input accept>`와 MIME 화이트리스트가 맞는지 확인(예: `accept="image/*"`만
  있는데 `application/pdf`를 보내면 사이트 JS가 무시할 수 있음). 파일 본문은 base64 4MiB 상한.
- **큰 파일**: 4MiB를 넘으면 `POST /upload`가 413. base64가 너무 길거나 파일 본문을 `upload_file` args에 넣지 않는다(400).

## 5. 실기기 결과 기록표 (까비 검수용)

| 날짜 | 기기·Android | WebView | 결과(`Uri.fromFile`/`content://`) | 메모·실패 지점 |
| --- | --- | --- | --- | --- |
| 2026-12-24 | 공기계(주민균 님 측 까비 공유 — 기종·Android·WebView 미기록) | 미기록 | **실패 — v0.8.2** | `POST /upload` → 기기 `GET /file/:id`(KV 단발 소비)는 정상. 파일 선택기 열기 단계에서 2회 모두 `시간 초과: 15000ms 안에 파일 선택기가 열리지 않았습니다` — user activation 없는 JS `el.click()` 때문으로 추정. 같은 페이지(`input[type=file][accept="image/*"]`)에 `DataTransfer`로 `File` 주입 + `change` 이벤트는 사진 2장 첨부·저장 정상 성공(우회 확인용 — 앱 기능 아님) |
| (대기) | v0.8.3 실제 터치 트리거 |  | **미확인** | 위 같은 페이지에서 `upload_file` → 실제 터치로 선택기 열림 → `Uri.fromFile` 전달 → 이미지 미리보기·저장까지 재확인 필요 |
