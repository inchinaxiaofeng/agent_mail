package com.agentmail.android.data

import java.util.Locale
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive

/**
 * Result of parsing a Markdown document with optional leading YAML frontmatter.
 */
data class ParsedDocument(
    val meta: Map<String, Any?>,
    val body: String,
)

/**
 * Exact YAML frontmatter parser and serializer matching `agent_mail/frontmatter.py`.
 *
 * - Only consumes a leading `---` block on line 1 through the first subsequent `---` line,
 *   leaving Markdown horizontal rules (`---`) in the body untouched.
 * - Preserves string scalars that look like YAML booleans, nulls, or numbers via JSON quoting.
 * - Supports inline lists (`[a, "b, c"]`), block sequences (`  - item`), comments, and CRLF input.
 */
object FrontmatterCodec {

    private val INT_RE = Regex("^(?:0|-?[1-9][0-9]*)$")
    private val NUMBER_LIKE_RE = Regex(
        "^[+-]?(?:[0-9]+(?:\\.[0-9]*)?|\\.[0-9]+)(?:[eE][+-]?[0-9]+)?$",
    )
    private val HEX_OR_OCT_RE = Regex("^(?:0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[0-9]+)$")
    private val BLOCK_ITEM_PREFIX_RE = Regex("^\\s*-\\s+")
    private val BLOCK_ITEM_STRIP_RE = Regex("^\\s*-\\s*")

    private val RESERVED_WORDS: Set<String> = setOf(
        "true",
        "false",
        "null",
        "yes",
        "no",
        "on",
        "off",
        "~",
        ".inf",
        "-.inf",
        "+.inf",
        ".nan",
    )

    private val SPECIAL_CHARS: Set<Char> = setOf(
        ':', '#', '"', '\'', '[', ']', '{', '}', ',',
        '&', '*', '!', '|', '>', '%', '@', '`', '\n', '\r', '\t',
    )

    private val json = Json { isLenient = false }

    /**
     * Parses YAML frontmatter and Markdown body from [text].
     */
    fun parseFrontmatter(text: String): ParsedDocument {
        val normalized = text.replace("\r\n", "\n")
        if (!normalized.startsWith("---\n") && normalized != "---") {
            return ParsedDocument(emptyMap(), normalized)
        }

        val lines = normalized.split("\n")
        var endIdx = -1
        for (idx in 1 until lines.size) {
            if (lines[idx].trim() == "---") {
                endIdx = idx
                break
            }
        }
        if (endIdx == -1) {
            return ParsedDocument(emptyMap(), normalized)
        }

        val fmLines = lines.subList(1, endIdx)
        val bodyLines = lines.subList(endIdx + 1, lines.size)
        var body = bodyLines.joinToString("\n")
        if (body.startsWith("\n")) {
            body = body.substring(1)
        }

        val data = LinkedHashMap<String, Any?>()
        var i = 0
        while (i < fmLines.size) {
            val line = fmLines[i]
            val stripped = line.trim()
            if (stripped.isEmpty() || stripped.startsWith("#")) {
                i += 1
                continue
            }

            val colonIdx = line.indexOf(':')
            if (colonIdx == -1) {
                i += 1
                continue
            }

            val key = line.substring(0, colonIdx).trim()
            val value = line.substring(colonIdx + 1).trim()

            if (value.isEmpty()) {
                val items = mutableListOf<Any?>()
                var j = i + 1
                while (j < fmLines.size) {
                    val nextLine = fmLines[j]
                    val nextStripped = nextLine.trim()
                    if (nextStripped.isEmpty() || nextStripped.startsWith("#")) {
                        j += 1
                        continue
                    }
                    if (BLOCK_ITEM_PREFIX_RE.containsMatchIn(nextLine) || nextStripped == "-") {
                        val itemRaw = BLOCK_ITEM_STRIP_RE.replaceFirst(nextLine, "")
                        items.add(parseScalar(itemRaw))
                        j += 1
                    } else {
                        break
                    }
                }
                if (items.isNotEmpty()) {
                    data[key] = items
                    i = j
                } else {
                    data[key] = null
                    i += 1
                }
            } else if (value.startsWith("[") && value.endsWith("]")) {
                data[key] = parseInlineList(value)
                i += 1
            } else {
                data[key] = parseScalar(value)
                i += 1
            }
        }

        return ParsedDocument(data, body)
    }

    /**
     * Serializes metadata map and Markdown body into YAML frontmatter format matching `frontmatter.py`.
     */
    fun dumpFrontmatter(data: Map<String, Any?>, body: String = ""): String {
        val lines = mutableListOf("---")
        for ((key, value) in data) {
            if (value is List<*>) {
                if (value.isEmpty()) {
                    lines.add("$key: []")
                } else {
                    lines.add("$key:")
                    for (item in value) {
                        lines.add("  - ${formatScalar(item)}")
                    }
                }
            } else {
                lines.add("$key: ${formatScalar(value)}")
            }
        }
        lines.add("---")

        val header = lines.joinToString("\n") + "\n"
        if (body.isNotEmpty()) {
            val normalizedBody = if (body.endsWith("\n")) body else "$body\n"
            return "$header\n$normalizedBody"
        }
        return header
    }

    private fun needsQuoting(value: String): Boolean {
        if (value.isEmpty()) return true
        if (value.first().isWhitespace() || value.last().isWhitespace()) return true
        if (value.first() in charArrayOf('-', '?', ':')) return true
        if (value.lowercase(Locale.ROOT) in RESERVED_WORDS) return true
        if (NUMBER_LIKE_RE.matches(value) || HEX_OR_OCT_RE.matches(value)) return true
        if (value.any { it in SPECIAL_CHARS }) return true
        return false
    }

    private fun formatScalar(value: Any?): String = when (value) {
        null -> "null"
        is Boolean -> if (value) "true" else "false"
        is Byte, is Short, is Int, is Long -> value.toString()
        is Float, is Double -> value.toString()
        else -> {
            val text = value.toString()
            if (needsQuoting(text)) {
                JsonPrimitive(text).toString()
            } else {
                text
            }
        }
    }

    private fun parseQuotedString(token: String): String {
        if (token.startsWith("\"") && token.endsWith("\"") && token.length >= 2) {
            try {
                return json.decodeFromString<String>(token)
            } catch (_: Exception) {
                // Fallback simple unescape for double-quoted YAML strings
            }
            val inner = token.substring(1, token.length - 1)
            return inner
                .replace("\\n", "\n")
                .replace("\\r", "\r")
                .replace("\\t", "\t")
                .replace("\\\"", "\"")
                .replace("\\\\", "\\")
        }
        if (token.startsWith("'") && token.endsWith("'") && token.length >= 2) {
            return token.substring(1, token.length - 1).replace("''", "'")
        }
        return token
    }

    private fun parseScalar(raw: String): Any? {
        val text = raw.trim()
        if (text.isEmpty()) return null

        val isDoubleQuoted = text.length >= 2 && text.startsWith("\"") && text.endsWith("\"")
        val isSingleQuoted = text.length >= 2 && text.startsWith("'") && text.endsWith("'")
        if (isDoubleQuoted || isSingleQuoted) {
            return parseQuotedString(text)
        }

        val lower = text.lowercase(Locale.ROOT)
        if (lower == "true") return true
        if (lower == "false") return false
        if (lower == "null" || lower == "~") return null
        if (INT_RE.matches(text)) {
            return text.toIntOrNull() ?: text.toLongOrNull() ?: text
        }
        return text
    }

    private fun parseInlineList(raw: String): List<Any?> {
        val inner = raw.substring(1, raw.length - 1).trim()
        if (inner.isEmpty()) return emptyList()

        val items = mutableListOf<Any?>()
        val buf = StringBuilder()
        var inQuote = '\u0000'
        var escaped = false

        for (ch in inner) {
            if (escaped) {
                buf.append(ch)
                escaped = false
                continue
            }
            if (inQuote == '"') {
                buf.append(ch)
                if (ch == '\\') {
                    escaped = true
                } else if (ch == '"') {
                    inQuote = '\u0000'
                }
                continue
            }
            if (inQuote == '\'') {
                buf.append(ch)
                if (ch == '\'') {
                    inQuote = '\u0000'
                }
                continue
            }
            when (ch) {
                '"', '\'' -> {
                    inQuote = ch
                    buf.append(ch)
                }
                ',' -> {
                    val token = buf.toString().trim()
                    if (token.isNotEmpty()) {
                        items.add(parseScalar(token))
                    }
                    buf.setLength(0)
                }
                else -> buf.append(ch)
            }
        }

        val tail = buf.toString().trim()
        if (tail.isNotEmpty()) {
            items.add(parseScalar(tail))
        }
        return items
    }
}
