package com.agentmail.android.data

import java.time.Duration
import java.time.Instant
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json

/**
 * Protocol v0.1 constants and domain models matching `PROTOCOL.md` and `agent_mail/models.py`.
 */
object ProtocolConstants {
    const val PROTOCOL_VERSION = "0.1"

    val MESSAGE_TYPES: List<String> = listOf(
        "plan.propose",
        "plan.update",
        "handoff",
        "review.request",
        "review.result",
        "question",
        "blocker",
        "decision",
        "status",
        "note",
    )

    val PRIORITIES: List<String> = listOf("low", "normal", "high", "urgent")

    val PLAN_STATUSES: List<String> = listOf("active", "paused", "done", "archived")

    val CLAIM_STATUSES: List<String> = listOf("active", "released")

    /** Message types that require attention / acknowledgment and trigger notifications. */
    val ACTIONABLE_TYPES: Set<String> = setOf(
        "blocker",
        "question",
        "review.request",
        "handoff",
    )
}

// Top-level aliases for direct import convenience
val MESSAGE_TYPES: List<String> get() = ProtocolConstants.MESSAGE_TYPES
val PRIORITIES: List<String> get() = ProtocolConstants.PRIORITIES
val PLAN_STATUSES: List<String> get() = ProtocolConstants.PLAN_STATUSES
val ACTIONABLE_TYPES: Set<String> get() = ProtocolConstants.ACTIONABLE_TYPES

internal val protocolJson = Json {
    ignoreUnknownKeys = true
    prettyPrint = true
    encodeDefaults = true
}

private val ISO_MILLIS_UTC_FORMATTER: DateTimeFormatter =
    DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'").withZone(ZoneOffset.UTC)

/** Formats an [Instant] as ISO-8601 UTC with millisecond precision (`YYYY-MM-DDTHH:MM:SS.sssZ`). */
fun utcNowIso(instant: Instant = Instant.now()): String = ISO_MILLIS_UTC_FORMATTER.format(instant)

/** Parses an ISO-8601 UTC timestamp string (accepting `Z`, `z`, offsets, or naive UTC). */
fun parseIsoInstant(raw: String?): Instant? {
    val text = raw?.trim().orEmpty()
    if (text.isEmpty()) return null
    val normalized = if (text.endsWith("z")) text.dropLast(1) + "Z" else text
    return runCatching { Instant.parse(normalized) }
        .recoverCatching { OffsetDateTime.parse(normalized).toInstant() }
        .recoverCatching { LocalDateTime.parse(normalized).toInstant(ZoneOffset.UTC) }
        .getOrNull()
}

private fun toStringList(value: Any?): List<String> = when (value) {
    null -> emptyList()
    is String -> if (value.isNotEmpty()) listOf(value) else emptyList()
    is Iterable<*> -> value.mapNotNull { item ->
        val str = item?.toString()
        if (!str.isNullOrEmpty()) str else null
    }
    else -> listOf(value.toString()).filter { it.isNotEmpty() }
}

private fun toBoolean(value: Any?, default: Boolean = false): Boolean = when (value) {
    is Boolean -> value
    is String -> value.equals("true", ignoreCase = true)
    is Number -> value.toInt() != 0
    else -> default
}

enum class MailViewFilter {
    ATTENTION,
    INBOX,
    ALL,
    SENT,
    ARCHIVED,
}

@Serializable
data class MailMessage(
    val id: String,
    val type: String = "note",
    val from: String = "",
    val to: List<String> = emptyList(),
    val cc: List<String> = emptyList(),
    val subject: String = "",
    val body: String = "",
    val createdAt: String = "",
    val node: String = "",
    val threadId: String = "",
    val replyTo: String? = null,
    val planId: String? = null,
    val priority: String = "normal",
    val expectsReply: Boolean = false,
    val repo: String = "",
    val branch: String = "",
    val commit: String = "",
    val touchedFiles: List<String> = emptyList(),
    val refs: List<String> = emptyList(),
    // Derived state evaluated for the configured agentId during snapshot build
    val isRead: Boolean = false,
    val isAcked: Boolean = false,
    val isArchived: Boolean = false,
    val isAddressedToMe: Boolean = false,
    val needsAttention: Boolean = false,
    val path: String = "",
    val targetSession: String? = null,
) {
    /** Collapsed single-line preview capped at [maxChars] matching `models.py`. */
    fun bodyPreview(maxChars: Int = 160): String {
        val collapsed = body.trim().split(Regex("\\s+")).filter { it.isNotEmpty() }.joinToString(" ")
        if (collapsed.length <= maxChars) return collapsed
        return collapsed.substring(0, (maxChars - 1).coerceAtLeast(1)).trimEnd() + "…"
    }

    /** True if this message is actionable (triggers alerts / highlights when unread). */
    fun isActionable(): Boolean =
        type in ACTIONABLE_TYPES || expectsReply || priority == "urgent" || priority == "high"

    /** Serializes protocol fields in exact `PROTOCOL.md` v0.1 frontmatter key order. */
    fun toFrontmatter(): Map<String, Any?> = linkedMapOf(
        "id" to id,
        "type" to type,
        "from" to from,
        "to" to to,
        "cc" to cc,
        "subject" to subject,
        "created_at" to createdAt,
        "node" to node,
        "thread_id" to threadId.ifBlank { id },
        "reply_to" to replyTo,
        "plan_id" to planId,
        "priority" to priority,
        "expects_reply" to expectsReply,
        "repo" to repo,
        "branch" to branch,
        "commit" to commit,
        "touched_files" to touchedFiles,
        "refs" to refs,
    ).apply { if (!targetSession.isNullOrEmpty()) put("target_session",targetSession) }

    companion object {
        fun fromFrontmatter(
            data: Map<String, Any?>,
            body: String,
            path: String = "",
        ): MailMessage {
            val msgId = data["id"]?.toString().orEmpty()
            val fromAgent = (data["from"] ?: data["from_agent"])?.toString().orEmpty()
            val rawThreadId = data["thread_id"]?.toString().orEmpty()
            val replyTo = data["reply_to"]?.toString()?.takeIf { it.isNotEmpty() }
            val planId = data["plan_id"]?.toString()?.takeIf { it.isNotEmpty() }
            return MailMessage(
                id = msgId,
                type = data["type"]?.toString()?.ifBlank { "note" } ?: "note",
                from = fromAgent,
                to = toStringList(data["to"]),
                cc = toStringList(data["cc"]),
                subject = data["subject"]?.toString().orEmpty(),
                body = body.ifEmpty { data["body"]?.toString().orEmpty() },
                createdAt = data["created_at"]?.toString().orEmpty(),
                node = data["node"]?.toString().orEmpty(),
                threadId = rawThreadId.ifBlank { msgId },
                replyTo = replyTo,
                planId = planId,
                priority = data["priority"]?.toString()?.ifBlank { "normal" } ?: "normal",
                expectsReply = toBoolean(data["expects_reply"], false),
                repo = data["repo"]?.toString().orEmpty(),
                branch = data["branch"]?.toString().orEmpty(),
                commit = data["commit"]?.toString().orEmpty(),
                touchedFiles = toStringList(data["touched_files"]),
                refs = toStringList(data["refs"]),
                path = path,
                targetSession = data["target_session"]?.toString()?.takeIf { it.isNotEmpty() },
            )
        }
    }
}

@Serializable
data class PlanUpdate(
    val id: String,
    val planId: String,
    val agentId: String,
    val createdAt: String = "",
    val node: String = "",
    val status: String? = null,
    val addParticipants: List<String> = emptyList(),
    val note: String = "",
    val path: String = "",
) {
    fun toFrontmatter(): Map<String, Any?> = linkedMapOf(
        "id" to id,
        "plan_id" to planId,
        "agent_id" to agentId,
        "created_at" to createdAt,
        "node" to node,
        "status" to status,
        "add_participants" to addParticipants,
    )

    companion object {
        fun fromFrontmatter(
            data: Map<String, Any?>,
            note: String,
            path: String = "",
        ): PlanUpdate {
            val statusVal = data["status"]?.toString()?.takeIf { it.isNotBlank() }
            return PlanUpdate(
                id = data["id"]?.toString().orEmpty(),
                planId = data["plan_id"]?.toString().orEmpty(),
                agentId = data["agent_id"]?.toString().orEmpty(),
                createdAt = data["created_at"]?.toString().orEmpty(),
                node = data["node"]?.toString().orEmpty(),
                status = statusVal,
                addParticipants = toStringList(data["add_participants"]),
                note = note.trim().ifEmpty { data["note"]?.toString().orEmpty() },
                path = path,
            )
        }
    }
}

@Serializable
data class CodingPlan(
    val id: String,
    val title: String,
    val baseStatus: String = "active",
    val status: String = "active",
    val createdBy: String = "",
    val createdAt: String = "",
    val updatedAt: String = "",
    val node: String = "",
    val repo: String = "",
    val branch: String = "",
    val baseParticipants: List<String> = emptyList(),
    val participants: List<String> = emptyList(),
    val body: String = "",
    val updates: List<PlanUpdate> = emptyList(),
    val path: String = "",
) {
    fun toBaseFrontmatter(): Map<String, Any?> = linkedMapOf(
        "id" to id,
        "title" to title,
        "status" to baseStatus,
        "created_by" to createdBy,
        "created_at" to createdAt,
        "updated_at" to createdAt.ifBlank { updatedAt },
        "node" to node,
        "repo" to repo,
        "branch" to branch,
        "participants" to baseParticipants,
    )

    companion object {
        fun fromFrontmatter(
            data: Map<String, Any?>,
            body: String,
            fallbackId: String = "",
            path: String = "",
        ): CodingPlan {
            val id = data["id"]?.toString()?.ifBlank { fallbackId } ?: fallbackId
            val createdBy = data["created_by"]?.toString().orEmpty()
            val createdAt = data["created_at"]?.toString().orEmpty()
            val updatedAt = data["updated_at"]?.toString()?.ifBlank { createdAt } ?: createdAt
            val baseStatus = data["status"]?.toString()?.ifBlank { "active" } ?: "active"
            val baseParticipants = toStringList(data["participants"])
            return CodingPlan(
                id = id,
                title = data["title"]?.toString().orEmpty(),
                baseStatus = baseStatus,
                status = baseStatus,
                createdBy = createdBy,
                createdAt = createdAt,
                updatedAt = updatedAt,
                node = data["node"]?.toString().orEmpty(),
                repo = data["repo"]?.toString().orEmpty(),
                branch = data["branch"]?.toString().orEmpty(),
                baseParticipants = baseParticipants,
                participants = baseParticipants,
                body = body.ifEmpty { data["body"]?.toString().orEmpty() },
                path = path,
            )
        }
    }
}

@Serializable
data class PeerAgent(
    @SerialName("agent_id") val agentId: String = "",
    @SerialName("node") val node: String = "",
    @SerialName("role") val role: String = "",
    @SerialName("capabilities") val capabilities: List<String> = emptyList(),
    @SerialName("repos") val repos: List<String> = emptyList(),
    @SerialName("note") val note: String = "",
    @SerialName("registered_at") val registeredAt: String = "",
    @SerialName("last_seen_at") val lastSeenAt: String = "",
) {
    fun toProtocolJson(): String = protocolJson.encodeToString(this) + "\n"
}

@Serializable
private data class ProtocolClaimPayload(
    @SerialName("agent_id") val agentId: String,
    @SerialName("branch") val branch: String,
    @SerialName("created_at") val createdAt: String,
    @SerialName("expires_at") val expiresAt: String,
    @SerialName("id") val id: String,
    @SerialName("is_active") val isActive: Boolean,
    @SerialName("is_expired") val isExpired: Boolean,
    @SerialName("node") val node: String,
    @SerialName("note") val note: String,
    @SerialName("paths") val paths: List<String>,
    @SerialName("plan_id") val planId: String,
    @SerialName("released_at") val releasedAt: String?,
    @SerialName("released_by") val releasedBy: String?,
    @SerialName("repo") val repo: String,
    @SerialName("status") val status: String,
)

@Serializable
data class FileClaim(
    @SerialName("id") val id: String = "",
    @SerialName("agent_id") val agentId: String = "",
    @SerialName("node") val node: String = "",
    @SerialName("repo") val repo: String = "",
    @SerialName("branch") val branch: String = "",
    @SerialName("paths") val paths: List<String> = emptyList(),
    @SerialName("plan_id") val planId: String = "",
    @SerialName("note") val note: String = "",
    @SerialName("created_at") val createdAt: String = "",
    @SerialName("expires_at") val expiresAt: String = "",
    @SerialName("status") val status: String = "active",
    @SerialName("released_at") val releasedAt: String? = null,
    @SerialName("released_by") val releasedBy: String? = null,
    @SerialName("is_active") val isActive: Boolean = false,
    @SerialName("is_expired") val isExpired: Boolean = false,
    @SerialName("remaining_seconds") val remainingSeconds: Long = 0L,
    @SerialName("path") val path: String = "",
) {
    /** Evaluates `isExpired`, `isActive`, and `remainingSeconds` against [now] matching `PROTOCOL.md` §9. */
    fun evaluate(now: Instant = Instant.now()): FileClaim {
        val expiresInstant = parseIsoInstant(expiresAt)
        val expired = when {
            expiresAt.isBlank() -> false
            expiresInstant == null -> true
            else -> !expiresInstant.isAfter(now)
        }
        val active = status == "active" && !expired
        val remaining = if (active && expiresInstant != null) {
            Duration.between(now, expiresInstant).seconds.coerceAtLeast(0L)
        } else {
            0L
        }
        return copy(
            isActive = active,
            isExpired = expired,
            remainingSeconds = remaining,
        )
    }

    /** Renders strictly schema-compliant `claims/<ulid>__<agent>.json` payload matching `models.py`. */
    fun toProtocolJson(now: Instant = Instant.now()): String {
        val eval = evaluate(now)
        val payload = ProtocolClaimPayload(
            agentId = eval.agentId,
            branch = eval.branch,
            createdAt = eval.createdAt,
            expiresAt = eval.expiresAt,
            id = eval.id,
            isActive = eval.isActive,
            isExpired = eval.isExpired,
            node = eval.node,
            note = eval.note,
            paths = eval.paths,
            planId = eval.planId,
            releasedAt = eval.releasedAt,
            releasedBy = eval.releasedBy,
            repo = eval.repo,
            status = eval.status,
        )
        return protocolJson.encodeToString(payload) + "\n"
    }
}

@Serializable
data class CursorState(
    @SerialName("agent_id") val agentId: String = "",
    @SerialName("node") val node: String = "",
    @SerialName("read_ids") val readIds: List<String> = emptyList(),
    @SerialName("acked_ids") val ackedIds: List<String> = emptyList(),
    @SerialName("archived_ids") val archivedIds: List<String> = emptyList(),
    @SerialName("updated_at") val updatedAt: String = "",
) {
    fun normalized(): CursorState = copy(
        readIds = readIds.toSet().sorted(),
        ackedIds = ackedIds.toSet().sorted(),
        archivedIds = archivedIds.toSet().sorted(),
    )

    fun toProtocolJson(): String = protocolJson.encodeToString(normalized()) + "\n"
}

@Serializable
data class AppSettings(
    val owner: String = "",
    val repo: String = "",
    val branch: String = "main",
    val token: String = "",
    val apiBaseUrl: String = DEFAULT_API_BASE_URL,
    val agentId: String = DEFAULT_AGENT_ID,
    val nodeName: String = DEFAULT_NODE_NAME,
    val syncIntervalMinutes: Int = DEFAULT_SYNC_INTERVAL_MINUTES,
    val notificationsEnabled: Boolean = true,
    val notifiedIds: Set<String> = emptySet(),
    val lastSyncAt: String = "",
    val lastTreeSha: String = "",
    val lastTreeEtag: String = "",
    val otaOwner: String = DEFAULT_OTA_OWNER,
    val otaRepo: String = DEFAULT_OTA_REPO,
    val otaBranch: String = DEFAULT_OTA_BRANCH,
    val otaPathPrefix: String = DEFAULT_OTA_PATH_PREFIX,
    val otaAutoCheck: Boolean = true,
) {
    val isConfigured: Boolean
        get() = owner.isNotBlank() && repo.isNotBlank() && token.isNotBlank()

    val hasToken: Boolean
        get() = token.isNotBlank()

    val tokenHint: String
        get() = when {
            token.isBlank() -> ""
            token.length <= 4 -> "****"
            else -> "****${token.takeLast(4)}"
        }

    val repoFullName: String
        get() = if (owner.isNotBlank() && repo.isNotBlank()) "$owner/$repo" else ""

    companion object {
        const val DEFAULT_BRANCH = "main"
        const val DEFAULT_API_BASE_URL = "https://api.github.com"
        const val DEFAULT_AGENT_ID = "human"
        const val DEFAULT_NODE_NAME = "android"
        const val DEFAULT_SYNC_INTERVAL_MINUTES = 15
        const val DEFAULT_OTA_OWNER = "inchinaxiaofeng"
        const val DEFAULT_OTA_REPO = "agent_mail"
        val DEFAULT_OTA_BRANCH = if (com.agentmail.android.BuildConfig.DEBUG) "dev" else "main"
        const val DEFAULT_OTA_PATH_PREFIX = "mobile_web"
    }
}

@Serializable
data class SyncSnapshot(
    val agentId: String = AppSettings.DEFAULT_AGENT_ID,
    val nodeName: String = AppSettings.DEFAULT_NODE_NAME,
    val syncedAt: String = "",
    val treeSha: String = "",
    val messages: List<MailMessage> = emptyList(),
    val plans: List<CodingPlan> = emptyList(),
    val peers: List<PeerAgent> = emptyList(),
    val claims: List<FileClaim> = emptyList(),
    val readIds: Set<String> = emptySet(),
    val ackedIds: Set<String> = emptySet(),
    val archivedIds: Set<String> = emptySet(),
) {
    val attentionMessages: List<MailMessage>
        get() = messages.filter { it.needsAttention }

    val unreadCount: Int
        get() = messages.count { !it.isArchived && it.isAddressedToMe && !it.isRead }

    val attentionCount: Int
        get() = attentionMessages.size

    val activePlans: List<CodingPlan>
        get() = plans.filter { it.status == "active" }

    val activeClaims: List<FileClaim>
        get() = claims.filter { it.isActive }

    fun planById(planId: String): CodingPlan? = plans.firstOrNull { it.id == planId }

    fun messageById(msgId: String): MailMessage? =
        messages.firstOrNull { it.id.equals(msgId, ignoreCase = true) }

    /** Returns all messages in [threadId] sorted chronologically ascending. */
    fun threadMessages(threadId: String): List<MailMessage> {
        val query = threadId.trim().uppercase(Locale.ROOT)
        if (query.isEmpty()) return emptyList()
        val resolvedTid = messages.firstOrNull {
            it.threadId.uppercase(Locale.ROOT) == query || it.id.uppercase(Locale.ROOT) == query
        }?.threadId ?: messages.firstOrNull {
            it.threadId.uppercase(Locale.ROOT).startsWith(query) ||
                it.id.uppercase(Locale.ROOT).startsWith(query)
        }?.threadId ?: return emptyList()

        return messages
            .filter { it.threadId == resolvedTid || it.id == resolvedTid }
            .sortedWith(compareBy<MailMessage> { it.id }.thenBy { it.createdAt })
    }

    /** Filters messages for UI views matching `agent_mail/web.py` view semantics. */
    fun filterMessages(
        view: MailViewFilter = MailViewFilter.INBOX,
        unreadOnly: Boolean = false,
        planId: String? = null,
        msgType: String? = null,
        query: String = "",
    ): List<MailMessage> {
        val qLower = query.trim().lowercase(Locale.ROOT)
        return messages.filter { msg ->
            val matchesView = when (view) {
                MailViewFilter.ATTENTION -> msg.needsAttention
                MailViewFilter.INBOX -> !msg.isArchived && msg.isAddressedToMe
                MailViewFilter.ALL -> !msg.isArchived
                MailViewFilter.SENT -> !msg.isArchived && msg.from == agentId
                MailViewFilter.ARCHIVED -> msg.isArchived
            }
            if (!matchesView) return@filter false
            if (unreadOnly && msg.isRead) return@filter false
            if (!planId.isNullOrBlank() && msg.planId != planId) return@filter false
            if (!msgType.isNullOrBlank() && msg.type != msgType) return@filter false
            if (qLower.isNotEmpty() && !matchesSearch(msg, qLower)) return@filter false
            true
        }
    }

    private fun matchesSearch(msg: MailMessage, qLower: String): Boolean {
        if (msg.subject.lowercase(Locale.ROOT).contains(qLower)) return true
        if (msg.body.lowercase(Locale.ROOT).contains(qLower)) return true
        if (msg.from.lowercase(Locale.ROOT).contains(qLower)) return true
        if (msg.planId?.lowercase(Locale.ROOT)?.contains(qLower) == true) return true
        if (msg.repo.lowercase(Locale.ROOT).contains(qLower)) return true
        if (msg.branch.lowercase(Locale.ROOT).contains(qLower)) return true
        if (msg.to.any { it.lowercase(Locale.ROOT).contains(qLower) }) return true
        if (msg.cc.any { it.lowercase(Locale.ROOT).contains(qLower) }) return true
        if (msg.touchedFiles.any { it.lowercase(Locale.ROOT).contains(qLower) }) return true
        return false
    }
}

data class SyncResult(
    val snapshot: SyncSnapshot,
    val notModified: Boolean = false,
    val fetchedBlobCount: Int = 0,
    val newActionableMessages: List<MailMessage> = emptyList(),
    val isInitialSync: Boolean = false,
    val errorMessage: String? = null,
)

data class RepoConnectionInfo(
    val fullName: String,
    val defaultBranch: String,
    val isPrivate: Boolean,
    val canPush: Boolean,
    val canPull: Boolean,
    val description: String = "",
    val repositoryId: Long = 0,
)
