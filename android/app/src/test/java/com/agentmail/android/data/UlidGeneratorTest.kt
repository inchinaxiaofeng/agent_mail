package com.agentmail.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class UlidGeneratorTest {

    @Before
    fun setUp() {
        UlidGenerator.resetForTesting()
    }

    @Test
    fun generateIdProduces26CharCrockfordBase32() {
        val alphabetSet = UlidGenerator.CROCKFORD_ALPHABET.toSet()
        val forbidden = setOf('I', 'L', 'O', 'U')

        repeat(50) {
            val id = UlidGenerator.generateId()
            assertEquals("ULID must be 26 chars: $id", 26, id.length)
            assertTrue("All chars must be Crockford Base32: $id", id.all { it in alphabetSet })
            assertTrue("Must not contain ambiguous Crockford chars: $id", id.none { it in forbidden })
        }
    }

    @Test
    fun generateIdIsMonotonicWithinSameMillisecondAndAcrossTime() {
        val fixedTs = 1_765_800_000_000L
        val sameMsIds = (1..200).map { UlidGenerator.generateId(nowMs = fixedTs) }

        for (i in 1 until sameMsIds.size) {
            assertTrue(
                "Expected ${sameMsIds[i - 1]} < ${sameMsIds[i]} at index $i",
                sameMsIds[i - 1] < sameMsIds[i],
            )
            assertEquals(
                "Same millisecond should share the 10-char timestamp prefix",
                sameMsIds[0].substring(0, 10),
                sameMsIds[i].substring(0, 10),
            )
        }

        val laterId = UlidGenerator.generateId(nowMs = fixedTs + 10L)
        assertTrue("Later timestamp must sort after earlier IDs", sameMsIds.last() < laterId)
        assertTrue(
            "Later timestamp prefix must be greater",
            sameMsIds.last().substring(0, 10) < laterId.substring(0, 10),
        )
    }

    @Test
    fun sanitizeTokenMatchesPythonIdsRules() {
        assertEquals("review-request", UlidGenerator.sanitizeToken("review.request"))
        assertEquals("review.request", UlidGenerator.sanitizeToken("review.request", allowDots = true))
        assertEquals("agent_name", UlidGenerator.sanitizeToken("Agent__Name"))
        assertFalse(UlidGenerator.sanitizeToken("a____b__c").contains("__"))
        assertEquals("a_b_c", UlidGenerator.sanitizeToken("a____b__c"))
        assertEquals("foo-bar", UlidGenerator.sanitizeToken("../foo/bar/"))
        assertEquals("macbook-pro", UlidGenerator.sanitizeToken("  MacBook Pro!  "))
        assertEquals("fallback-id", UlidGenerator.sanitizeToken("///...", fallback = "fallback-id"))
        assertEquals("fallback-id", UlidGenerator.sanitizeToken(null, fallback = "fallback-id"))

        val truncated = UlidGenerator.sanitizeToken("abcde-fghij-klmno", maxLen = 6)
        assertEquals("abcde", truncated)
    }
}
