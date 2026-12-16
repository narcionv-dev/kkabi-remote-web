package com.kkabi.remoteweb.relay

/**
 * 아주 작은 JSON 파서/직렬화기.
 *
 * 이 앱은 `org.json`을 단위 테스트에서 쓸 수 없다(안드로이드 스텁이 빈 값을 돌려준다).
 * 명령·결과 계약은 단순한 객체/배열/문자열/숫자뿐이라, 직접 구현해 JVM 테스트로 그대로 검증한다.
 *
 * 값 표현: 객체 = `Map<String, Any?>`, 배열 = `List<Any?>`, 숫자 = `Double`/`Long`/`Int`,
 * 문자열 = `String`, 참/거짓 = `Boolean`, 없음 = `null`.
 */
class JsonParseException(message: String) : Exception(message)

object Json {

    fun obj(vararg pairs: Pair<String, Any?>): Map<String, Any?> = linkedMapOf(*pairs)

    fun parse(text: String?): Any? {
        val source = text?.trim() ?: throw JsonParseException("빈 JSON")
        if (source.isEmpty()) throw JsonParseException("빈 JSON")
        val reader = Reader(source)
        val value = reader.readValue()
        reader.skipWhitespace()
        if (!reader.atEnd()) throw JsonParseException("JSON 뒤에 남는 문자: ${reader.position}")
        return value
    }

    /** 파싱 실패를 null로 감싼 편의 함수(계약상 값이 없을 수 있는 자리에서만 쓴다). */
    fun parseOrNull(text: String?): Any? = try {
        parse(text)
    } catch (e: JsonParseException) {
        null
    }

    fun stringify(value: Any?): String = StringBuilder().also { write(it, value) }.toString()

    private fun write(out: StringBuilder, value: Any?) {
        when (value) {
            null -> out.append("null")
            is String -> writeString(out, value)
            is Boolean -> out.append(if (value) "true" else "false")
            is Int, is Long, is Short, is Byte -> out.append(value.toString())
            is Float -> writeNumber(out, value.toDouble())
            is Double -> writeNumber(out, value)
            is Map<*, *> -> {
                out.append('{')
                var first = true
                for ((key, item) in value) {
                    if (key == null) continue
                    if (!first) out.append(',')
                    first = false
                    writeString(out, key.toString())
                    out.append(':')
                    write(out, item)
                }
                out.append('}')
            }
            is Iterable<*> -> {
                out.append('[')
                var first = true
                for (item in value) {
                    if (!first) out.append(',')
                    first = false
                    write(out, item)
                }
                out.append(']')
            }
            is Array<*> -> write(out, value.toList())
            is IntArray -> write(out, value.toList())
            is DoubleArray -> write(out, value.toList())
            is LongArray -> write(out, value.toList())
            else -> writeString(out, value.toString())
        }
    }

    private fun writeNumber(out: StringBuilder, value: Double) {
        if (value.isNaN() || value.isInfinite()) {
            out.append("null")
            return
        }
        // 1.0 처럼 소수점이 남으면 JS 쪽에서 어색하므로 정수는 정수로 쓴다.
        if (value == value.toLong().toDouble() && kotlin.math.abs(value) < 9.007199254740992E15) {
            out.append(value.toLong().toString())
        } else {
            out.append(value.toString())
        }
    }

    private fun writeString(out: StringBuilder, value: String) {
        out.append('"')
        for (ch in value) {
            when (ch) {
                '"' -> out.append("\\\"")
                '\\' -> out.append("\\\\")
                '\n' -> out.append("\\n")
                '\r' -> out.append("\\r")
                '\t' -> out.append("\\t")
                '\b' -> out.append("\\b")
                '\u000C' -> out.append("\\f")
                else -> if (ch < ' ') {
                    out.append("\\u")
                    out.append(ch.code.toString(16).padStart(4, '0'))
                } else {
                    out.append(ch)
                }
            }
        }
        out.append('"')
    }

    // ---- 읽기 헬퍼 ---------------------------------------------------------
}

fun Map<String, Any?>.str(key: String): String? = this[key] as? String

fun Map<String, Any?>.objOrNull(key: String): Map<String, Any?>? {
    val value = this[key]
    if (value !is Map<*, *>) return null
    @Suppress("UNCHECKED_CAST")
    return value as? Map<String, Any?> ?: value.entries.associate { it.key.toString() to it.value }
}

fun Map<String, Any?>.num(key: String): Double? = (this[key] as? Number)?.toDouble()

fun Map<String, Any?>.int(key: String): Int? = (this[key] as? Number)?.toInt()

fun Map<String, Any?>.bool(key: String): Boolean? = this[key] as? Boolean

private class Reader(private val source: String) {

        var position: Int = 0
            private set

        fun atEnd(): Boolean = position >= source.length

        fun skipWhitespace() {
            while (position < source.length && source[position].isWhitespace()) position += 1
        }

        fun readValue(): Any? {
            skipWhitespace()
            if (atEnd()) throw JsonParseException("값이 일찍 끝났습니다")
            return when (val ch = source[position]) {
                '{' -> readObject()
                '[' -> readArray()
                '"' -> readString()
                't' -> readLiteral("true", true)
                'f' -> readLiteral("false", false)
                'n' -> readLiteral("null", null)
                else -> if (ch == '-' || ch.isDigit()) readNumber() else throw JsonParseException("알 수 없는 문자: $ch")
            }
        }

        private fun readObject(): Map<String, Any?> {
            position += 1 // {
            val result = LinkedHashMap<String, Any?>()
            skipWhitespace()
            if (!atEnd() && source[position] == '}') {
                position += 1
                return result
            }
            while (true) {
                skipWhitespace()
                if (atEnd() || source[position] != '"') throw JsonParseException("객체 키가 문자열이 아닙니다")
                val key = readString()
                skipWhitespace()
                if (atEnd() || source[position] != ':') throw JsonParseException("키 뒤에 : 가 없습니다")
                position += 1
                result[key] = readValue()
                skipWhitespace()
                if (atEnd()) throw JsonParseException("객체가 닫히지 않았습니다")
                when (source[position]) {
                    ',' -> position += 1
                    '}' -> {
                        position += 1
                        return result
                    }
                    else -> throw JsonParseException("객체 구분자가 올바르지 않습니다")
                }
            }
        }

        private fun readArray(): List<Any?> {
            position += 1 // [
            val result = ArrayList<Any?>()
            skipWhitespace()
            if (!atEnd() && source[position] == ']') {
                position += 1
                return result
            }
            while (true) {
                result.add(readValue())
                skipWhitespace()
                if (atEnd()) throw JsonParseException("배열이 닫히지 않았습니다")
                when (source[position]) {
                    ',' -> position += 1
                    ']' -> {
                        position += 1
                        return result
                    }
                    else -> throw JsonParseException("배열 구분자가 올바르지 않습니다")
                }
            }
        }

        private fun readString(): String {
            position += 1 // "
            val builder = StringBuilder()
            while (true) {
                if (atEnd()) throw JsonParseException("문자열이 닫히지 않았습니다")
                val ch = source[position]
                when {
                    ch == '"' -> {
                        position += 1
                        return builder.toString()
                    }
                    ch == '\\' -> {
                        position += 1
                        if (atEnd()) throw JsonParseException("이스케이프가 끝나지 않았습니다")
                        when (val escaped = source[position]) {
                            '"' -> builder.append('"')
                            '\\' -> builder.append('\\')
                            '/' -> builder.append('/')
                            'b' -> builder.append('\b')
                            'f' -> builder.append('\u000C')
                            'n' -> builder.append('\n')
                            'r' -> builder.append('\r')
                            't' -> builder.append('\t')
                            'u' -> {
                                if (position + 4 >= source.length) throw JsonParseException("\\u 뒤가 짧습니다")
                                val hex = source.substring(position + 1, position + 5)
                                val code = hex.toIntOrNull(16) ?: throw JsonParseException("\\u 값이 올바르지 않습니다")
                                builder.append(code.toChar())
                                position += 4
                            }
                            else -> throw JsonParseException("알 수 없는 이스케이프: $escaped")
                        }
                        position += 1
                    }
                    else -> {
                        builder.append(ch)
                        position += 1
                    }
                }
            }
        }

        private fun readNumber(): Any {
            val start = position
            if (!atEnd() && source[position] == '-') position += 1
            while (!atEnd() && source[position].isDigit()) position += 1
            var isInteger = true
            if (!atEnd() && source[position] == '.') {
                isInteger = false
                position += 1
                while (!atEnd() && source[position].isDigit()) position += 1
            }
            if (!atEnd() && (source[position] == 'e' || source[position] == 'E')) {
                isInteger = false
                position += 1
                if (!atEnd() && (source[position] == '+' || source[position] == '-')) position += 1
                while (!atEnd() && source[position].isDigit()) position += 1
            }
            val text = source.substring(start, position)
            if (text.isEmpty() || text == "-") throw JsonParseException("숫자 형식이 올바르지 않습니다")
            if (isInteger) {
                val longValue = text.toLongOrNull() ?: return text.toDoubleOrNull()
                    ?: throw JsonParseException("숫자가 너무 큽니다: $text")
                return if (longValue in Int.MIN_VALUE..Int.MAX_VALUE) longValue.toInt() else longValue
            }
            return text.toDoubleOrNull() ?: throw JsonParseException("숫자 형식이 올바르지 않습니다: $text")
        }

        private fun readLiteral(literal: String, value: Any?): Any? {
            if (!source.startsWith(literal, position)) throw JsonParseException("알 수 없는 값")
            position += literal.length
            return value
        }
}
