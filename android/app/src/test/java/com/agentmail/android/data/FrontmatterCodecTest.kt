package com.agentmail.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class FrontmatterCodecTest {

    @Test
    fun scalarTypesAndStringPreservationRoundtrip() {
        val meta = linkedMapOf<String, Any?>(
            "plain" to "hello-world",
            "empty_str" to "",
            "bool_true" to true,
            "bool_false" to false,
            "null_val" to null,
            "int_pos" to 123,
            "int_zero" to 0,
            "int_neg" to -42,
            // String literals that look like YAML booleans, nulls, or numbers
            "str_true" to "true",
            "str_false" to "false",
            "str_true_upper" to "TRUE",
            "str_null" to "null",
            "str_tilde" to "~",
            "str_yes" to "yes",
            "str_no" to "no",
            "str_on" to "on",
            "str_off" to "off",
            "str_int" to "123",
            "str_zero" to "0",
            "str_neg" to "-42",
            "str_float" to "3.14",
            "str_octal" to "007",
            "str_hex" to "0x1A",
        )
        val body = "Simple markdown body.\n"
        val dumped = FrontmatterCodec.dumpFrontmatter(meta, body)
        val parsed = FrontmatterCodec.parseFrontmatter(dumped)

        assertEquals(meta, parsed.meta)
        assertEquals(body, parsed.body)

        assertEquals(true, parsed.meta["bool_true"])
        assertEquals(false, parsed.meta["bool_false"])
        assertNull(parsed.meta["null_val"])
        assertTrue(parsed.meta["int_pos"] is Int)
        assertTrue(parsed.meta["int_zero"] is Int)
        assertTrue(parsed.meta["int_neg"] is Int)

        val stringKeys = listOf(
            "empty_str", "str_true", "str_false", "str_true_upper", "str_null",
            "str_tilde", "str_yes", "str_no", "str_on", "str_off",
            "str_int", "str_zero", "str_neg", "str_float", "str_octal", "str_hex",
        )
        for (key in stringKeys) {
            assertTrue("$key must stay String", parsed.meta[key] is String)
        }
    }

    @Test
    fun specialCharactersQuotesAndPaddedWhitespaceRoundtrip() {
        val meta = linkedMapOf<String, Any?>(
            "colon" to "Re: auth: v2: migration",
            "hash" to "Fix issue #123 # urgent",
            "double_quotes" to "He said \"hello, world\"",
            "single_quotes" to "It's working 'as expected'",
            "both_quotes" to "Mix of \"double\" and 'single' quotes",
            "backslash" to """C:\Users\dev\repo\file.py""",
            "leading_space" to "   leading spaces",
            "trailing_space" to "trailing spaces   ",
            "both_spaces" to "  padded on both sides  ",
            "tab_char" to "col1\tcol2",
            "leading_dash" to "-leading-dash",
            "leading_question" to "?query",
            "leading_colon" to ":colon-start",
            "brackets" to "[not, a, list]",
            "braces" to "{key: value}",
            "unicode" to "计划评审: auth-v2 #1 (中文)",
        )
        val body = "Body with details.\n"
        val dumped = FrontmatterCodec.dumpFrontmatter(meta, body)
        val parsed = FrontmatterCodec.parseFrontmatter(dumped)

        assertEquals(meta, parsed.meta)
        assertEquals(body, parsed.body)
    }

    @Test
    fun emptyAndMultilineListsRoundtrip() {
        val meta = linkedMapOf<String, Any?>(
            "empty_list" to emptyList<Any?>(),
            "simple_list" to listOf("agy", "cc", "codex"),
            "tricky_list" to listOf(
                "plain",
                "with: colon",
                "issue #42",
                "quoted \"value\"",
                "it's ok",
                "  padded item  ",
                "true",
                "123",
                "-dash-item",
                true,
                false,
                42,
                null,
                "",
            ),
        )
        val dumped = FrontmatterCodec.dumpFrontmatter(meta, "List body\n")
        assertTrue(dumped.contains("empty_list: []\n"))
        assertTrue(dumped.contains("simple_list:\n  - agy\n  - cc\n  - codex\n"))

        val parsed = FrontmatterCodec.parseFrontmatter(dumped)
        assertEquals(meta, parsed.meta)
        assertEquals("List body\n", parsed.body)

        val tricky = parsed.meta["tricky_list"] as List<*>
        assertTrue(tricky[6] is String)
        assertTrue(tricky[7] is String)
        assertEquals(true, tricky[9])
        assertEquals(false, tricky[10])
        assertEquals(42, tricky[11])
        assertNull(tricky[12])
        assertEquals("", tricky[13])
    }

    @Test
    fun inlineListAndCommentsParsing() {
        val raw = buildString {
            append("---\n")
            append("# Header comment\n")
            append("empty: []\n")
            append("inline: [alpha, \"beta, gamma\", 'it''s', \"true\", true, \"123\", 123, null]\n")
            append("block:\n")
            append("  # comment inside list\n")
            append("  - first\n")
            append("  - 'second: item'\n")
            append("nullable:\n")
            append("next_key: value\n")
            append("---\n")
            append("\n")
            append("Paragraph\n")
        }

        val parsed = FrontmatterCodec.parseFrontmatter(raw)
        assertEquals(emptyList<Any?>(), parsed.meta["empty"])
        assertEquals(
            listOf("alpha", "beta, gamma", "it's", "true", true, "123", 123, null),
            parsed.meta["inline"],
        )
        val inline = parsed.meta["inline"] as List<*>
        assertTrue(inline[3] is String)
        assertEquals(true, inline[4])
        assertTrue(inline[5] is String)
        assertEquals(123, inline[6])
        assertEquals(listOf("first", "second: item"), parsed.meta["block"])
        assertNull(parsed.meta["nullable"])
        assertEquals("value", parsed.meta["next_key"])
        assertEquals("Paragraph\n", parsed.body)
    }

    @Test
    fun horizontalRulesInsideBodyUntouched() {
        val meta = linkedMapOf<String, Any?>(
            "id" to "01JTESTMESSAGE000000000001",
            "subject" to "Design doc with horizontal rules",
            "tags" to listOf("rfc", "auth"),
        )
        val body = buildString {
            append("# Overview\n\n")
            append("First section.\n\n")
            append("---\n\n")
            append("Second section after horizontal rule.\n\n")
            append("```yaml\n")
            append("---\n")
            append("nested: true\n")
            append("---\n")
            append("```\n\n")
            append("---\n")
            append("Final line.\n")
        }

        val dumped = FrontmatterCodec.dumpFrontmatter(meta, body)
        val parsed = FrontmatterCodec.parseFrontmatter(dumped)
        assertEquals(meta, parsed.meta)
        assertEquals(body, parsed.body)
    }

    @Test
    fun emptyBodyNonFrontmatterAndCrlf() {
        val dumped = FrontmatterCodec.dumpFrontmatter(mapOf("k" to "v"), "")
        val parsedEmpty = FrontmatterCodec.parseFrontmatter(dumped)
        assertEquals(mapOf<String, Any?>("k" to "v"), parsedEmpty.meta)
        assertEquals("", parsedEmpty.body)

        val crlfDoc = "---\r\na: 1\r\nb: \"two: 2\"\r\n---\r\n\r\nLine 1\r\n---\r\nLine 2\r\n"
        val parsedCrlf = FrontmatterCodec.parseFrontmatter(crlfDoc)
        assertEquals(mapOf<String, Any?>("a" to 1, "b" to "two: 2"), parsedCrlf.meta)
        assertEquals("Line 1\n---\nLine 2\n", parsedCrlf.body)

        val plain = "# Just markdown\n\n---\nSection 2\n"
        val parsedPlain = FrontmatterCodec.parseFrontmatter(plain)
        assertEquals(emptyMap<String, Any?>(), parsedPlain.meta)
        assertEquals(plain, parsedPlain.body)

        val unclosed = "---\nkey: value\nno closing delimiter\n"
        val parsedUnclosed = FrontmatterCodec.parseFrontmatter(unclosed)
        assertEquals(emptyMap<String, Any?>(), parsedUnclosed.meta)
        assertEquals(unclosed, parsedUnclosed.body)
    }
}
