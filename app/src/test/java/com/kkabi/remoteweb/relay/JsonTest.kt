package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class JsonTest {

    @Test
    fun `객체와 배열을 읽고 쓴다`() {
        val value = Json.parse("""{"a":1,"b":[true,false,null,"x"],"c":{"d":-2.5}}""")
        assertTrue(value is Map<*, *>)
        @Suppress("UNCHECKED_CAST")
        val map = value as Map<String, Any?>
        assertEquals(1, map["a"])
        assertEquals(listOf<Any?>(true, false, null, "x"), map["b"])
        @Suppress("UNCHECKED_CAST")
        val nested = map["c"] as Map<String, Any?>
        assertEquals(-2.5, nested["d"])
    }

    @Test
    fun `문자열 이스케이프를 되돌린다`() {
        val value = Json.parse("""{"text":"줄1\n줄2 \"인용\" \\ 끝"}""") as Map<*, *>
        assertEquals("줄1\n줄2 \"인용\" \\ 끝", value["text"])
    }

    @Test
    fun `직렬화는 따옴표와 제어문자를 안전하게 만든다`() {
        val text = "a\"b\\c\nd\te"
        val encoded = Json.stringify(Json.obj("k" to text))
        assertEquals("""{"k":"a\"b\\c\nd\te"}""", encoded)
        @Suppress("UNCHECKED_CAST")
        val roundTrip = Json.parse(encoded) as Map<String, Any?>
        assertEquals(text, roundTrip["k"])
    }

    @Test
    fun `정수는 소수점 없이, 실수는 그대로 쓴다`() {
        assertEquals("""{"n":3,"f":0.5}""", Json.stringify(Json.obj("n" to 3.0, "f" to 0.5)))
        assertEquals("""{"n":3}""", Json.stringify(Json.obj("n" to 3)))
    }

    @Test
    fun `숫자가 아닌 더블은 null로 쓴다`() {
        assertEquals("""{"v":null}""", Json.stringify(Json.obj("v" to Double.NaN)))
    }

    @Test
    fun `깨진 JSON은 예외`() {
        for (bad in listOf("", "{", "{\"a\":}", "[1,]", "{\"a\":1}x", "\"abc", "{a:1}")) {
            try {
                Json.parse(bad)
                throw AssertionError("예외가 나야 한다: $bad")
            } catch (expected: JsonParseException) {
                // 정상
            }
        }
        assertNull(Json.parseOrNull("{"))
    }

    @Test
    fun `null과 빈 객체를 다룬다`() {
        assertNull(Json.parse("null"))
        assertEquals(emptyMap<String, Any?>(), Json.parse("{}"))
        assertEquals(emptyList<Any?>(), Json.parse("[]"))
        assertEquals("{}", Json.stringify(emptyMap<String, Any?>()))
    }

    @Test
    fun `맵 확장 헬퍼로 값을 꺼낸다`() {
        val map = Json.parse("""{"s":"x","n":2,"b":true}""") as Map<String, Any?>
        assertEquals("x", map.str("s"))
        assertEquals(2.0, map.num("n") ?: 0.0, 0.0)
        assertEquals(2, map.int("n") ?: -1)
        assertEquals(true, map.bool("b"))
        assertNull(map.str("없음"))
    }
}
