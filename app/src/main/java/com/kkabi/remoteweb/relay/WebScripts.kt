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
