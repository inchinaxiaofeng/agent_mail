package com.agentmail.android.data

import java.math.BigInteger
import java.security.SecureRandom
import java.util.Locale

/**
 * Generates 26-character Crockford Base32 monotonic ULIDs and sanitizes protocol filename tokens.
 *
 * Matches the Python reference implementation in `agent_mail/ids.py` 100%:
 * - Layout: 48-bit UTC millisecond timestamp (10 chars) + 80-bit cryptographic randomness (16 chars).
 * - Monotonic within the same millisecond in a single process.
 * - `sanitizeToken` strips path separators and collapses double underscores (`__`).
 */
object UlidGenerator {

    const val CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    private const val RAND_BITS = 80
    private val RAND_MASK: BigInteger = BigInteger.ONE.shiftLeft(RAND_BITS).subtract(BigInteger.ONE)
    private val MASK_5_BITS: BigInteger = BigInteger.valueOf(0x1FL)

    private val secureRandom = SecureRandom()
    private val lock = Any()
    private var lastMs: Long = -1L
    private var lastRand: BigInteger = BigInteger.ZERO

    private val NON_TOKEN_NO_DOTS = Regex("[^a-z0-9_-]+")
    private val NON_TOKEN_WITH_DOTS = Regex("[^a-z0-9._-]+")
    private val MULTI_DOTS = Regex("\\.{2,}")
    private val MULTI_UNDERSCORES = Regex("_{2,}")
    private val MULTI_DASHES = Regex("-{2,}")

    /**
     * Generates a 26-character, lexicographically time-sortable ULID.
     */
    fun generateId(nowMs: Long = System.currentTimeMillis()): String {
        val ms: Long
        val rand: BigInteger
        synchronized(lock) {
            if (nowMs > lastMs) {
                lastMs = nowMs
                lastRand = random80Bits()
            } else {
                lastRand = lastRand.add(BigInteger.ONE)
                if (lastRand > RAND_MASK) {
                    lastMs += 1L
                    lastRand = BigInteger.ZERO
                }
            }
            ms = lastMs
            rand = lastRand
        }
        return encodeBase32Long(ms, 10) + encodeBase32BigInt(rand, 16)
    }

    /**
     * Converts an arbitrary string into a safe, filename-friendly token matching `ids.py`.
     *
     * Guarantees no path separators and no double underscores (`__`), so tokens can be safely
     * joined with `__` in filenames without delimiter ambiguity.
     */
    fun sanitizeToken(
        value: String?,
        fallback: String = "unknown",
        maxLen: Int = 64,
        allowDots: Boolean = false,
    ): String {
        val raw = (value ?: "").trim().lowercase(Locale.ROOT)
        var cleaned = if (allowDots) {
            MULTI_DOTS.replace(NON_TOKEN_WITH_DOTS.replace(raw, "-"), ".")
        } else {
            NON_TOKEN_NO_DOTS.replace(raw, "-")
        }

        // Collapse repeated underscores so '__' never appears inside a token.
        cleaned = MULTI_UNDERSCORES.replace(cleaned, "_")
        cleaned = MULTI_DASHES.replace(cleaned, "-")
        cleaned = cleaned.trim { it == '-' || it == '_' || it == '.' }

        if (maxLen > 0 && cleaned.length > maxLen) {
            cleaned = cleaned.substring(0, maxLen).trimEnd { it == '-' || it == '_' || it == '.' }
        }

        return cleaned.ifEmpty { fallback }
    }

    internal fun resetForTesting() {
        synchronized(lock) {
            lastMs = -1L
            lastRand = BigInteger.ZERO
        }
    }

    private fun random80Bits(): BigInteger {
        val bytes = ByteArray(10)
        secureRandom.nextBytes(bytes)
        return BigInteger(1, bytes)
    }

    private fun encodeBase32Long(value: Long, length: Int): String {
        val chars = CharArray(length)
        var v = value
        for (idx in length - 1 downTo 0) {
            chars[idx] = CROCKFORD_ALPHABET[(v and 0x1FL).toInt()]
            v = v ushr 5
        }
        return String(chars)
    }

    private fun encodeBase32BigInt(value: BigInteger, length: Int): String {
        val chars = CharArray(length)
        var v = value
        for (idx in length - 1 downTo 0) {
            chars[idx] = CROCKFORD_ALPHABET[v.and(MASK_5_BITS).toInt()]
            v = v.shiftRight(5)
        }
        return String(chars)
    }
}
