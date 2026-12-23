package com.kkabi.remoteweb.relay

import org.json.JSONObject

/**
 * 페이지에 주입하는 JS 조각(문자열) 만들기 — v0.4.0 `type`·`scroll`.
 *
 * ## 왜 문자열을 직접 만드나
 * 명령 인자(selector·글자)는 바깥에서 온 값이므로 **반드시 따옴표·역슬래시·줄바꿈·제어문자를
 * 이스케이프**해야 한다. 여기서는 Android 표준인 `JSONObject.quote`를 먼저 쓰고, JVM 단위 테스트처럼
 * `org.json` 스텁이 값을 돌려주지 않는 환경에서는 같은 규칙의 [Json.stringify]로 대신한다
 * (둘 다 JSON 문자열 규칙이라 결과가 같다).
 *
 * ## 응답에 값을 담지 않는다
 * 입력 결과로는 **글자 수(length)**만 돌려준다. 비밀번호 칸에 넣은 값이 중계 결과·로그로
 * 되돌아가지 않게 하기 위해서다.
 */
object WebScripts {

    const val MAX_TEXT_LENGTH = 10_000
    const val MAX_SELECTOR_LENGTH = 2_000

    /** 스크롤 동작. JS `ScrollBehavior`와 같은 값만 허용한다. */
    val SCROLL_BEHAVIORS = setOf("instant", "smooth", "auto")

    const val DEFAULT_SCROLL_BEHAVIOR = "instant"

    /** JS 문자열 리터럴로 안전하게 감싼다. */
    fun quote(text: String): String {
        val viaPlatform = runCatching { JSONObject.quote(text) }.getOrNull()
        if (viaPlatform != null && viaPlatform.length >= 2 && viaPlatform.startsWith('"') && viaPlatform.endsWith('"')) {
            return viaPlatform
        }
        return Json.stringify(text)
    }

    private fun bool(value: Boolean): String = if (value) "true" else "false"

    /**
     * `type` 명령 스크립트.
     *
     * - `input`·`textarea`·`contenteditable`만 대상으로 한다(그 밖은 실패로 돌려준다).
     * - 프레임워크(React·Vue)가 인식하도록 **native value setter**로 값을 넣은 뒤
     *   `input`·`change` 이벤트를 발생시킨다.
     * - [submit]이면 Enter 키 이벤트를 보내고, 폼이 있으면 `requestSubmit()`(없으면 `submit()`)까지 한다.
     */
    fun typeScript(selector: String, text: String, clear: Boolean, submit: Boolean): String =
        "(function(){" +
            "var sel=" + quote(selector) + ";" +
            "var text=" + quote(text) + ";" +
            "var clear=" + bool(clear) + ";" +
            "var submit=" + bool(submit) + ";" +
            "var el=null;try{el=document.querySelector(sel);}catch(e){return JSON.stringify({ok:false,reason:'selector 형식 오류'});}" +
            "if(!el){return JSON.stringify({ok:false,reason:'요소를 찾지 못했습니다'});}" +
            "var tag=String(el.tagName||'');" +
            "var editable=(el.isContentEditable===true)||tag==='INPUT'||tag==='TEXTAREA';" +
            "if(!editable){return JSON.stringify({ok:false,reason:'입력할 수 없는 요소입니다: '+tag});}" +
            "try{el.scrollIntoView({block:'center',inline:'center'});}catch(e){}" +
            "try{el.focus({preventScroll:true});}catch(e){try{el.focus();}catch(e2){}}" +
            "var value='';" +
            "if(el.isContentEditable===true){" +
            "try{var before=clear?'':String(el.textContent||'');el.textContent=before+text;value=String(el.textContent||'');}" +
            "catch(e){return JSON.stringify({ok:false,reason:'입력할 수 없는 요소입니다'});}" +
            "}else{" +
            "value=(clear?'':String(el.value==null?'':el.value))+text;" +
            "var proto=(tag==='TEXTAREA'&&window.HTMLTextAreaElement)?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;" +
            "try{var setter=Object.getOwnPropertyDescriptor(proto,'value');" +
            "if(setter&&setter.set){setter.set.call(el,value);}else{el.value=value;}}" +
            "catch(e){try{el.value=value;}catch(e2){return JSON.stringify({ok:false,reason:'입력할 수 없는 요소입니다'});}}" +
            "}" +
            "try{el.dispatchEvent(new Event('input',{bubbles:true}));}catch(e){}" +
            "try{el.dispatchEvent(new Event('change',{bubbles:true}));}catch(e){}" +
            "var submitted=false;" +
            "if(submit){" +
            "['keydown','keypress','keyup'].forEach(function(t){" +
            "try{el.dispatchEvent(new KeyboardEvent(t,{key:'Enter',code:'Enter',keyCode:13,which:13,bubbles:true}));}catch(e){}});" +
            "var form=el.form||null;" +
            "if(form){try{if(typeof form.requestSubmit==='function'){form.requestSubmit();}else{form.submit();}submitted=true;}catch(e){submitted=false;}}" +
            "}" +
            "return JSON.stringify({ok:true,tag:tag,length:value.length,submitted:submitted});})()"

    /**
     * `tap_selector`·`click`(selector) 공용 좌표 탐색 스크립트(v0.7.0).
     *
     * 요소를 뷰포트 가운데로 스크롤(`behavior:'instant'`)한 뒤 **CSS px 중앙 좌표**와 뷰포트
     * 메타데이터(`viewport`·`visualViewport`·`dpr`·`scrollX/Y`)를 돌려준다. 실제 `MotionEvent` 탭은
     * Kotlin([com.kkabi.remoteweb.relay.WebCommandRunner])이 [com.kkabi.remoteweb.geometry.CoordinateMapper]로
     * 좌표를 바꿔 dispatch한다.
     *
     * 실패는 표준 reason(`code`)으로 돌려준다:
     * `not_found`(없음·형식 오류) · `in_iframe`(상위 문서에 없고 iframe 존재) · `not_visible`(크기 0·숨김) ·
     * `offscreen`(뷰포트 밖) · `obscured_by`(다른 요소가 덮음 — `coveredBy`에 덮은 태그) ·
     * `disabled`(v0.7.1 — `el.disabled` 또는 `aria-disabled="true"`).
     *
     * v0.7.1 — 탭 **전** 페이지 스냅샷(`before`)도 함께 돌려준다(클릭 검증용 — `TapVerifier`가 탭 뒤
     * 스냅샷과 비교한다). 선택 인자 appeared·disappeared·stateSelector는 스냅샷에서 볼 요소다.
     */
    fun tapSelectorScript(
        selector: String,
        appeared: String? = null,
        disappeared: String? = null,
        stateSelector: String? = null,
    ): String {
        val appearedLit = appeared?.let { quote(it) } ?: "null"
        val disappearedLit = disappeared?.let { quote(it) } ?: "null"
        val stateLit = stateSelector?.let { quote(it) } ?: "null"
        return "(function(){" +
            "var sel=" + quote(selector) + ";" +
            "var el=null;try{el=document.querySelector(sel);}catch(e){return JSON.stringify({ok:false,code:'not_found',reason:'selector 형식 오류',selectorError:true});}" +
            "if(!el){" +
            "var hasFrame=false;try{hasFrame=document.querySelectorAll('iframe,frame').length>0;}catch(e){}" +
            "if(hasFrame){return JSON.stringify({ok:false,code:'in_iframe',reason:'요소가 iframe 안에 있을 수 있습니다(상위 문서에서 찾지 못했습니다)'});}" +
            "return JSON.stringify({ok:false,code:'not_found',reason:'요소를 찾지 못했습니다'});}" +
            "var dis=false;try{dis=(el.disabled===true)||(String(el.getAttribute('aria-disabled')||'').toLowerCase()==='true');}catch(e){}" +
            "if(dis){return JSON.stringify({ok:false,code:'disabled',reason:'요소가 비활성화 상태입니다'});}" +
            "function q(s){if(!s)return null;try{return document.querySelector(s);}catch(e){return null;}}" +
            "function st(x){if(!x)return '';return [String(x.tagName||''),x.disabled?'1':'0',x.checked?'1':'0'," +
            "String(x.getAttribute&&x.getAttribute('aria-disabled')||'')," +
            "String(x.getAttribute&&x.getAttribute('aria-expanded')||'')," +
            "String(x.className||''),String(x.innerText||'').length].join('|');}" +
            "var body0=document.body?String(document.body.innerText||''):'';" +
            "var sample0=body0.slice(0,4000);var h0=2166136261;" +
            "for(var i0=0;i0<sample0.length;i0++){h0^=sample0.charCodeAt(i0);h0=Math.imul(h0,16777619)>>>0;}" +
            "var ae0=document.activeElement||null;var chk0=0;" +
            "try{chk0=document.querySelectorAll('input:checked').length;}catch(e){}" +
            "var before={url:String(location.href||''),title:String(document.title||''),textLen:body0.length," +
            "domHash:(h0>>>0).toString(16),active:ae0?String(ae0.tagName||'')+'#'+String(ae0.id||''):'',checked:chk0," +
            "scrollX:Math.round(window.scrollX||0),scrollY:Math.round(window.scrollY||0)," +
            "appeared:!!q(" + appearedLit + "),disappeared:!q(" + disappearedLit + "),state:st(q(" + stateLit + "))};" +
            "var bx=Number(window.scrollX)||0,by=Number(window.scrollY)||0;" +
            "try{el.scrollIntoView({block:'center',inline:'center',behavior:'instant'});}catch(e){try{el.scrollIntoView({block:'center',inline:'center'});}catch(e2){}}" +
            "var scrolled=(Math.abs((Number(window.scrollX)||0)-bx)>0.5)||(Math.abs((Number(window.scrollY)||0)-by)>0.5);" +
            "var st=null;try{st=window.getComputedStyle(el);}catch(e){}" +
            "if(st&&(st.visibility==='hidden'||st.display==='none'||Number(st.opacity)===0)){return JSON.stringify({ok:false,code:'not_visible',reason:'요소가 보이지 않습니다'});}" +
            "var r=el.getBoundingClientRect();" +
            "if(!r||r.width<=0||r.height<=0){return JSON.stringify({ok:false,code:'not_visible',reason:'요소가 보이지 않습니다(크기 0)'});}" +
            "var cx=r.left+r.width/2,cy=r.top+r.height/2;" +
            "var vv=window.visualViewport||null;" +
            "var vw=vv?(Number(vv.width)||0):(Number(window.innerWidth)||0);" +
            "var vh=vv?(Number(vv.height)||0):(Number(window.innerHeight)||0);" +
            "var ox=vv?(Number(vv.offsetLeft)||0):0,oy=vv?(Number(vv.offsetTop)||0):0;" +
            "var ix=cx-ox,iy=cy-oy;" +
            "if(vw<=0||vh<=0||ix<0||iy<0||ix>vw||iy>vh){return JSON.stringify({ok:false,code:'offscreen',reason:'요소가 뷰포트 밖에 있습니다',x:cx,y:cy});}" +
            "var hit=null;try{hit=document.elementFromPoint(ix,iy);}catch(e){}" +
            "if(!hit){return JSON.stringify({ok:false,code:'offscreen',reason:'요소 위치에서 화면 요소를 찾지 못했습니다',x:cx,y:cy});}" +
            "if(hit!==el&&!el.contains(hit)){return JSON.stringify({ok:false,code:'obscured_by',reason:'요소가 다른 요소에 가려져 있습니다',coveredBy:String(hit.tagName||''),x:cx,y:cy});}" +
            "return JSON.stringify({ok:true,tag:String(el.tagName||''),text:String(el.innerText||el.value||'').slice(0,120)," +
            "x:cx,y:cy,scrolled:scrolled," +
            "viewport:{width:(Number(window.innerWidth)||0),height:(Number(window.innerHeight)||0)}," +
            "visualViewport:vv?{width:vw,height:vh,offsetLeft:ox,offsetTop:oy,scale:(Number(vv.scale)||0)}:null," +
            "dpr:(Number(window.devicePixelRatio)||0),scrollX:(Number(window.scrollX)||0),scrollY:(Number(window.scrollY)||0)," +
            "before:before});})()"
    }

    /**
     * v0.8.3 — `upload_file`이 파일 선택기를 열기 위해 **실제 터치 좌표**를 찾는 스크립트.
     *
     * v0.8.0~0.8.2의 [fileChooserTriggerScript]는 JS `el.click()`으로 열었으나, Chromium WebView는
     * user activation 없는 스크립트 클릭으로는 파일 선택기를 열지 않는다(실기기 2회 `15,000ms` 타임아웃).
     * 그래서 [tapSelectorScript]와 같은 방식으로 요소를 뷰포트 가운데로 스크롤하고 CSS px 중앙 좌표와
     * viewport 메타데이터를 돌려준다 — Kotlin이 [com.kkabi.remoteweb.geometry.CoordinateMapper]로 바꿔
     * `dispatchPointTap`(`MotionEvent` DOWN/UP)으로 누른다.
     *
     * - [selector]가 있으면 그 요소를 대상으로 한다(`input[type=file]` 또는 업로드 버튼·label).
     * - [selector]가 없으면 문서의 첫 `input[type=file]`을 대상으로 한다.
     * - 대상이 숨겨진 `input[type=file]`이면(display:none·0 크기) 연결된 `<label>`(`el.labels` 또는
     *   `label[for=id]`)을 대신 누른다 — label 클릭은 Chromium에서도 파일 선택기를 연다.
     * - 직접 누르려고 했는데 다른 요소가 덮고 있고 그 요소가 입력의 label(또는 그 자식)이면 label을 누른다.
     * - 보이는 입력도 label도 없으면 `code:'not_visible'`을 돌려준다(실행기가 JS 클릭 폴백을 시도한다).
     * - 실패는 표준 reason(`not_found`/`in_iframe`/`not_visible`/`disabled`/`offscreen`/`obscured_by`)과
     *   `{ ok:false, code, reason }`으로 돌려준다. 성공은 `{ ok:true, tag, type, mode, x, y, scrolled,
     *   viewport, visualViewport, dpr, scrollX, scrollY }` — `mode`는 `selector`/`first_file_input`/`label`.
     */
    fun fileChooserTapScript(selector: String?): String {
        val target = if (selector != null) {
            "var el=null;try{el=document.querySelector(" + quote(selector) + ");}catch(e){return JSON.stringify({ok:false,code:'not_found',reason:'selector 형식 오류'});}" +
                "if(!el){" +
                "var hasFrame=false;try{hasFrame=document.querySelectorAll('iframe,frame').length>0;}catch(e){}" +
                "if(hasFrame){return JSON.stringify({ok:false,code:'in_iframe',reason:'요소가 iframe 안에 있을 수 있습니다(상위 문서에서 찾지 못했습니다)'});}" +
                "return JSON.stringify({ok:false,code:'not_found',reason:'업로드 요소를 찾지 못했습니다'});}"
        } else {
            "var el=null;try{el=document.querySelector('input[type=file]');}catch(e){}" +
                "if(!el){return JSON.stringify({ok:false,code:'not_found',reason:'input[type=file] 요소가 없습니다'});}"
        }
        val mode = if (selector != null) quote("selector") else quote("first_file_input")
        return "(function(){" + target +
            "var dis=false;try{dis=(el.disabled===true)||(String(el.getAttribute('aria-disabled')||'').toLowerCase()==='true');}catch(e){}" +
            "if(dis){return JSON.stringify({ok:false,code:'disabled',reason:'요소가 비활성화 상태입니다'});}" +
            "var tag=String(el.tagName||'');" +
            "var type=String(el.getAttribute('type')||el.type||'').toLowerCase();" +
            "var isFile=(tag==='INPUT'&&type==='file');" +
            "function rectOf(x){try{return x.getBoundingClientRect();}catch(e){return null;}}" +
            "function shown(x){if(!x)return false;var s=null;try{s=window.getComputedStyle(x);}catch(e){}" +
            "if(s&&(s.display==='none'||s.visibility==='hidden'))return false;var r=rectOf(x);return !!r&&r.width>0.5&&r.height>0.5;}" +
            "function findLabel(x){var lab=null;try{if(x.labels&&x.labels.length){lab=x.labels[0];}}catch(e){}" +
            "if(!lab){var id=String(x.id||'');if(id){var ls=document.querySelectorAll('label[for]');for(var i=0;i<ls.length;i++){if(String(ls[i].getAttribute('for')||'')===id){lab=ls[i];break;}}}}return lab;}" +
            "function probe(x,m){" +
            "var bx=Number(window.scrollX)||0,by=Number(window.scrollY)||0;" +
            "try{x.scrollIntoView({block:'center',inline:'center',behavior:'instant'});}catch(e){try{x.scrollIntoView({block:'center',inline:'center'});}catch(e2){}}" +
            "var scrolled=(Math.abs((Number(window.scrollX)||0)-bx)>0.5)||(Math.abs((Number(window.scrollY)||0)-by)>0.5);" +
            "var r=rectOf(x);" +
            "if(!r||r.width<=0||r.height<=0){return {ok:false,code:'not_visible',reason:'요소가 보이지 않습니다(크기 0)'};}" +
            "var cx=r.left+r.width/2,cy=r.top+r.height/2;" +
            "var vv=window.visualViewport||null;" +
            "var vw=vv?(Number(vv.width)||0):(Number(window.innerWidth)||0);" +
            "var vh=vv?(Number(vv.height)||0):(Number(window.innerHeight)||0);" +
            "var ox=vv?(Number(vv.offsetLeft)||0):0,oy=vv?(Number(vv.offsetTop)||0):0;" +
            "var ix=cx-ox,iy=cy-oy;" +
            "if(vw<=0||vh<=0||ix<0||iy<0||ix>vw||iy>vh){return {ok:false,code:'offscreen',reason:'요소가 뷰포트 밖에 있습니다'};}" +
            "var hit=null;try{hit=document.elementFromPoint(ix,iy);}catch(e){}" +
            "if(!hit){return {ok:false,code:'offscreen',reason:'요소 위치에서 화면 요소를 찾지 못했습니다'};}" +
            "if(hit!==x&&!(x.contains&&x.contains(hit))){return {ok:false,code:'obscured_by',reason:'요소가 다른 요소에 가려져 있습니다',coveredBy:String(hit.tagName||'')};}" +
            "return {ok:true,tag:tag,type:type,mode:m,x:cx,y:cy,scrolled:scrolled," +
            "viewport:{width:(Number(window.innerWidth)||0),height:(Number(window.innerHeight)||0)}," +
            "visualViewport:vv?{width:vw,height:vh,offsetLeft:ox,offsetTop:oy,scale:(Number(vv.scale)||0)}:null," +
            "dpr:(Number(window.devicePixelRatio)||0),scrollX:(Number(window.scrollX)||0),scrollY:(Number(window.scrollY)||0)};" +
            "}" +
            "var res=null;var m=" + mode + ";" +
            "if(shown(el)){res=probe(el,m);}" +
            "if((!res||res.ok!==true)&&isFile){" +
            "var lab=findLabel(el);" +
            "if(lab&&lab!==el&&shown(lab)){var labRes=probe(lab,'label');" +
            "if(labRes.ok===true||!res){res=labRes;}}" +
            "}" +
            "if(!res){return JSON.stringify({ok:false,code:'not_visible',reason:isFile?'파일 입력이 숨겨져 있고 화면에 보이는 label도 없습니다 — 업로드 버튼을 selector로 지정하세요':'요소가 보이지 않습니다'});}" +
            "return JSON.stringify(res);" +
            "})()"
    }

    /**
     * v0.8.0 — `upload_file`이 파일 선택기를 열기 위해 페이지에서 클릭하는 스크립트(JS `el.click()`).
     *
     * v0.8.3부터는 1순위가 [fileChooserTapScript] + 실제 터치(`dispatchPointTap`)다. 이 스크립트는
     * 화면에 보이는 파일 입력도 label도 없을 때만 마지막 수단으로 시도한다.
     *
     * - [selector]가 있으면 그 요소를 클릭한다(`input[type=file]`이거나, 숨겨진 file input을 여는
     *   업로드 버튼·label).
     * - [selector]가 없으면 문서의 첫 `input[type=file]`(숨김 포함)을 클릭한다.
     * - 요소가 없거나 비활성화면 `{ ok:false, code, reason }`을 돌려준다(실행기가 실패로 닫고 파일을 지운다).
     * - 실제 클릭이 곧바로 `onShowFileChooser`를 부르면 컨테이너가 장전된 파일을 콜백에 채운다.
     */
    fun fileChooserTriggerScript(selector: String?): String {
        val target = if (selector != null) {
            "var el=null;try{el=document.querySelector(" + quote(selector) + ");}catch(e){return JSON.stringify({ok:false,code:'not_found',reason:'selector 형식 오류'});}" +
                "if(!el){return JSON.stringify({ok:false,code:'not_found',reason:'업로드 요소를 찾지 못했습니다'});}"
        } else {
            "var el=null;try{el=document.querySelector('input[type=file]');}catch(e){}" +
                "if(!el){return JSON.stringify({ok:false,code:'not_found',reason:'input[type=file] 요소가 없습니다'});}"
        }
        val mode = if (selector != null) quote("selector") else quote("first_file_input")
        return "(function(){" + target +
            "var dis=false;try{dis=(el.disabled===true)||(String(el.getAttribute('aria-disabled')||'').toLowerCase()==='true');}catch(e){}" +
            "if(dis){return JSON.stringify({ok:false,code:'disabled',reason:'요소가 비활성화 상태입니다'});}" +
            "var tag=String(el.tagName||'');" +
            "var type=String(el.getAttribute('type')||el.type||'').toLowerCase();" +
            "try{if(typeof el.focus==='function'){el.focus({preventScroll:true});}}catch(e){}" +
            "try{el.click();}catch(e){return JSON.stringify({ok:false,code:'click_failed',reason:'요소를 클릭할 수 없습니다: '+tag});}" +
            "return JSON.stringify({ok:true,tag:tag,type:type,mode:" + mode + "});})()"
    }

    /**
     * `scroll` 명령 스크립트. [selector]가 있으면 그 요소를 화면 가운데로 가져오고,
     * 없으면 [x]·[y] 좌표로 문서를 스크롤한다(음수는 0으로 보정).
     */
    fun scrollScript(selector: String?, x: Int?, y: Int?, behavior: String?): String {
        val safeBehavior = behavior?.trim()?.lowercase()?.takeIf { it in SCROLL_BEHAVIORS } ?: DEFAULT_SCROLL_BEHAVIOR
        if (selector != null) {
            return "(function(){" +
                "var sel=" + quote(selector) + ";" +
                "var el=null;try{el=document.querySelector(sel);}catch(e){return JSON.stringify({ok:false,reason:'selector 형식 오류'});}" +
                "if(!el){return JSON.stringify({ok:false,reason:'요소를 찾지 못했습니다'});}" +
                "try{el.scrollIntoView({block:'center',inline:'center',behavior:" + quote(safeBehavior) + "});}" +
                "catch(e){try{el.scrollIntoView();}catch(e2){}}" +
                "return JSON.stringify({ok:true,x:Math.round(window.scrollX||0),y:Math.round(window.scrollY||0)});})()"
        }

        val left = (x ?: 0).coerceAtLeast(0)
        val top = (y ?: 0).coerceAtLeast(0)
        return "(function(){" +
            "try{window.scrollTo({left:$left,top:$top,behavior:" + quote(safeBehavior) + "});}" +
            "catch(e){window.scrollTo($left,$top);}" +
            "return JSON.stringify({ok:true,x:Math.round(window.scrollX||0),y:Math.round(window.scrollY||0)," +
            "height:Math.round((document.body&&document.body.scrollHeight)||0)});})()"
    }
}
