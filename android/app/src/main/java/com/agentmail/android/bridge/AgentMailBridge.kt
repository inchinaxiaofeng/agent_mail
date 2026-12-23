package com.agentmail.android.bridge

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.webkit.JavascriptInterface
import android.webkit.WebView
import com.agentmail.android.AgentMailApp
import com.agentmail.android.BuildConfig
import com.agentmail.android.data.AppSettings
import com.agentmail.android.data.CodingPlan
import com.agentmail.android.data.CursorState
import com.agentmail.android.data.FileClaim
import com.agentmail.android.data.MailMessage
import com.agentmail.android.data.PeerAgent
import com.agentmail.android.data.PlanUpdate
import com.agentmail.android.data.RepoConnectionInfo
import com.agentmail.android.data.SyncSnapshot
import com.agentmail.android.ota.OtaCheckResult
import com.agentmail.android.ota.OtaStatus
import com.agentmail.android.sync.NotificationHelper
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import org.json.JSONObject

/**
 * Host callbacks delegated from [AgentMailBridge] to `MainActivity`.
 */
interface BridgeHost {
    fun onBundleReady()
    fun consumePendingThreadId(): String?
    suspend fun requestNotificationPermission(): Boolean
    fun reloadBundle()
}

/**
 * Asynchronous JSBridge exposed to the WebView as `window.AgentMailNative`.
 *
 * All 16 native methods execute off the UI thread on [Dispatchers.IO] and resolve back to JS
 * on the main thread via `window.__agentMailBridgeResolve(callId, ok, payloadJson)`.
 *
 * Security invariant: Raw GitHub PAT tokens are NEVER serialized back to JavaScript — only
 * `hasToken: Boolean` and `tokenHint: String` (e.g. `"****abcd"`) are exposed.
 */
class AgentMailBridge(
    private val context: Context,
    private val app: AgentMailApp,
    private val webView: WebView,
    private val scope: CoroutineScope,
    private val host: BridgeHost,
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
    }

    @Volatile
    private var destroyed: Boolean = false

    fun destroy() {
        destroyed = true
    }

    @JavascriptInterface
    fun markBundleReady() {
        mainHandler.post {
            if (!destroyed) {
                host.onBundleReady()
            }
        }
    }

    @JavascriptInterface
    fun invoke(callId: String, method: String, argsJson: String) {
        if (destroyed) return
        scope.launch(Dispatchers.IO) {
            try {
                val args = parseArgsObject(argsJson)
                val result: JsonElement = when (method) {
                    "mailboxes" -> app.external.call(args)
                    "getBootstrap" -> handleGetBootstrap()
                    "getSnapshot" -> handleGetSnapshot()
                    "syncNow" -> handleSyncNow(args)
                    "sendMessage" -> handleSendMessage(args)
                    "markMessages" -> handleMarkMessages(args)
                    "createPlan" -> handleCreatePlan(args)
                    "postPlanUpdate" -> handlePostPlanUpdate(args)
                    "registerPresence" -> handleRegisterPresence(args)
                    "releaseClaim" -> handleReleaseClaim(args)
                    "saveSettings" -> handleSaveSettings(args)
                    "testConnection" -> handleTestConnection(args)
                    "clearCache" -> handleClearCache()
                    "requestNotificationPermission" -> handleRequestNotificationPermission()
                    "checkOtaUpdate" -> handleCheckOtaUpdate(args)
                    "reloadBundle" -> handleReloadBundle()
                    "rollbackOta" -> handleRollbackOta(args)
                    else -> throw IllegalArgumentException("Unknown bridge method: $method")
                }
                resolveJsCall(callId, ok = true, payloadJson = result.toString())
            } catch (t: Throwable) {
                val message = t.message?.takeIf { it.isNotBlank() } ?: t.javaClass.simpleName
                val errPayload = buildJsonObject {
                    put("error", message)
                    put("message", message)
                    put("type", t.javaClass.simpleName)
                }
                resolveJsCall(callId, ok = false, payloadJson = errPayload.toString())
            }
        }
    }

    /**
     * Pushes a native-originated event into the WebView via
     * `window.__agentMailNativeEvent(eventName, payloadJson)`.
     */
    fun pushNativeEvent(eventName: String, payload: JsonObject) {
        if (destroyed) return
        val quotedEvent = quoteJsString(eventName)
        val quotedPayload = quoteJsString(payload.toString())
        val script =
            "window.__agentMailNativeEvent && window.__agentMailNativeEvent($quotedEvent, $quotedPayload);"
        mainHandler.post {
            if (!destroyed) {
                webView.evaluateJavascript(script, null)
            }
        }
    }

    // ------------------------------------------------------------------
    // 16 Contract Method Handlers
    // ------------------------------------------------------------------

    private fun handleGetBootstrap(): JsonObject {
        val settings = app.settingsStore.getSettings()
        val otaStatus = app.otaBundleManager.getStatus()
        val snapshot = app.repository.loadCachedSnapshot()
        val pendingThreadId = host.consumePendingThreadId()
        return buildJsonObject {
            put("platform", "android")
            put("appVersion", BuildConfig.VERSION_NAME)
            put("appVersionCode", BuildConfig.VERSION_CODE)
            put("bundleSource", otaStatus.bundleSource)
            put("bundleSha", otaStatus.bundleSha)
            put("bundleVersion", otaStatus.bundleVersion)
            put("hasNotificationPermission", NotificationHelper.hasNotificationPermission(context))
            if (!pendingThreadId.isNullOrBlank()) {
                put("pendingThreadId", pendingThreadId)
            } else {
                put("pendingThreadId", JsonNull)
            }
            put("settings", serializeSettings(settings))
            put("ota", serializeOtaInfo(settings, otaStatus))
            put("snapshot", serializeSnapshot(snapshot))
        }
    }

    private fun handleGetSnapshot(): JsonObject {
        val snapshot = app.repository.loadCachedSnapshot()
        return serializeSnapshot(snapshot)
    }

    private suspend fun handleSyncNow(args: JsonObject): JsonObject {
        val forceFull = args.optBoolean("forceFullRebuild", "force", default = false)
        val result = app.repository.syncNow(forceFullRebuild = forceFull)
        return buildJsonObject {
            put("notModified", result.notModified)
            put("fetchedBlobCount", result.fetchedBlobCount)
            put("isInitialSync", result.isInitialSync)
            put("newActionableCount", result.newActionableMessages.size)
            put("snapshot", serializeSnapshot(result.snapshot))
        }
    }

    private suspend fun handleSendMessage(args: JsonObject): JsonObject {
        val msg = app.repository.sendMessage(
            to = args.optStringList("to"),
            subject = args.optString("subject").orEmpty(),
            body = args.optString("body").orEmpty(),
            type = args.optString("type")?.ifBlank { "note" } ?: "note",
            cc = args.optStringList("cc"),
            planId = args.optString("planId", "plan_id")?.ifBlank { null },
            threadId = args.optString("threadId", "thread_id")?.ifBlank { null },
            replyTo = args.optString("replyTo", "reply_to")?.ifBlank { null },
            priority = args.optString("priority")?.ifBlank { "normal" } ?: "normal",
            expectsReply = args.optBoolean("expectsReply", "expects_reply", default = false),
            repo = args.optString("repo").orEmpty(),
            branch = args.optString("branch").orEmpty(),
            commit = args.optString("commit").orEmpty(),
            touchedFiles = args.optStringList("touchedFiles", "touched_files"),
            refs = args.optStringList("refs"),
        )
        return buildJsonObject {
            put("message", serializeMessage(msg))
            put("snapshot", serializeSnapshot(app.repository.snapshotFlow.value))
        }
    }

    private suspend fun handleMarkMessages(args: JsonObject): JsonObject {
        val ids = args.optStringList("msgIds", "messageIds", "ids", "msgId", "id")
        val read = args.optBoolean("read", default = true)
        val ack = args.optBoolean("ack", default = false)
        val archive = args.optBoolean("archive", default = false)
        val cursor = app.repository.markMessages(
            msgIds = ids,
            read = read,
            ack = ack,
            archive = archive,
        )
        return buildJsonObject {
            put("cursor", serializeCursor(cursor))
            put("snapshot", serializeSnapshot(app.repository.snapshotFlow.value))
        }
    }

    private suspend fun handleCreatePlan(args: JsonObject): JsonObject {
        val plan = app.repository.createPlan(
            title = args.optString("title").orEmpty(),
            planId = args.optString("planId", "plan_id", "id")?.ifBlank { null },
            body = args.optString("body").orEmpty(),
            repo = args.optString("repo").orEmpty(),
            branch = args.optString("branch").orEmpty(),
            participants = args.optStringList("participants"),
            status = args.optString("status")?.ifBlank { "active" } ?: "active",
        )
        return buildJsonObject {
            put("plan", serializePlan(plan))
            put("snapshot", serializeSnapshot(app.repository.snapshotFlow.value))
        }
    }

    private suspend fun handlePostPlanUpdate(args: JsonObject): JsonObject {
        val update = app.repository.postPlanUpdate(
            planId = args.optString("planId", "plan_id").orEmpty(),
            note = args.optString("note").orEmpty(),
            status = args.optString("status")?.ifBlank { null },
            addParticipants = args.optStringList("addParticipants", "add_participants"),
        )
        return buildJsonObject {
            put("update", serializePlanUpdate(update))
            put("snapshot", serializeSnapshot(app.repository.snapshotFlow.value))
        }
    }

    private suspend fun handleRegisterPresence(args: JsonObject): JsonObject {
        val capabilities = args.optStringList("capabilities").ifEmpty {
            listOf("review", "decisions", "mobile")
        }
        val peer = app.repository.registerPresence(
            role = args.optString("role")?.ifBlank { "human" } ?: "human",
            capabilities = capabilities,
            note = args.optString("note").orEmpty(),
            repos = args.optStringList("repos"),
        )
        return buildJsonObject {
            put("peer", serializePeer(peer))
            put("snapshot", serializeSnapshot(app.repository.snapshotFlow.value))
        }
    }

    private suspend fun handleReleaseClaim(args: JsonObject): JsonObject {
        val claimId = args.optString("claimId", "claim_id", "id").orEmpty().trim()
        require(claimId.isNotEmpty()) { "claimId is required" }

        val snapshot = app.repository.snapshotFlow.value
        val existing = snapshot.claims.firstOrNull { it.id == claimId }
            ?: FileClaim(
                id = claimId,
                agentId = args.optString("agentId", "agent_id").orEmpty(),
                path = args.optString("path").orEmpty(),
            )
        val released = app.repository.releaseClaim(existing)
        return buildJsonObject {
            put("claim", serializeClaim(released))
            put("snapshot", serializeSnapshot(app.repository.snapshotFlow.value))
        }
    }

    private fun handleSaveSettings(args: JsonObject): JsonObject {
        val current = app.settingsStore.getSettings()
        val incomingToken = args.optString("token")?.trim().orEmpty()
        val clearToken = args.optBoolean("clearToken", default = false)
        val resolvedToken = when {
            clearToken -> ""
            incomingToken.isNotEmpty() -> incomingToken
            else -> current.token
        }

        val updated = current.copy(
            owner = args.optString("owner") ?: current.owner,
            repo = args.optString("repo") ?: current.repo,
            branch = args.optString("branch") ?: current.branch,
            token = resolvedToken,
            apiBaseUrl = args.optString("apiBaseUrl", "api_base_url") ?: current.apiBaseUrl,
            agentId = args.optString("agentId", "agent_id") ?: current.agentId,
            nodeName = args.optString("nodeName", "node_name") ?: current.nodeName,
            syncIntervalMinutes = args.optInt("syncIntervalMinutes", "sync_interval_minutes")
                ?: current.syncIntervalMinutes,
            notificationsEnabled = args.optNullableBoolean("notificationsEnabled", "notifications_enabled")
                ?: current.notificationsEnabled,
            otaOwner = args.optString("otaOwner", "ota_owner") ?: current.otaOwner,
            otaRepo = args.optString("otaRepo", "ota_repo") ?: current.otaRepo,
            otaBranch = args.optString("otaBranch", "ota_branch") ?: current.otaBranch,
            otaPathPrefix = args.optString("otaPathPrefix", "ota_path_prefix") ?: current.otaPathPrefix,
            otaAutoCheck = args.optNullableBoolean("otaAutoCheck", "ota_auto_check") ?: current.otaAutoCheck,
        )

        val repoChanged = current.owner.trim() != updated.owner.trim() ||
            current.repo.trim() != updated.repo.trim() ||
            current.branch.trim() != updated.branch.trim() ||
            current.apiBaseUrl.trim().trimEnd('/') != updated.apiBaseUrl.trim().trimEnd('/')

        app.settingsStore.saveSettings(updated)
        if (repoChanged) {
            app.repository.clearLocalCache()
        }
        app.applySyncSchedule()

        val saved = app.settingsStore.getSettings()
        val otaStatus = app.otaBundleManager.getStatus()
        return buildJsonObject {
            put("settings", serializeSettings(saved))
            put("ota", serializeOtaInfo(saved, otaStatus))
            put("repoChanged", repoChanged)
        }
    }

    private suspend fun handleTestConnection(args: JsonObject): JsonObject {
        val current = app.settingsStore.getSettings()
        val incomingToken = args.optString("token")?.trim().orEmpty()
        val effective = current.copy(
            owner = args.optString("owner")?.trim()?.ifBlank { current.owner } ?: current.owner,
            repo = args.optString("repo")?.trim()?.ifBlank { current.repo } ?: current.repo,
            branch = args.optString("branch")?.trim()?.ifBlank { current.branch } ?: current.branch,
            token = incomingToken.ifBlank { current.token },
            apiBaseUrl = args.optString("apiBaseUrl", "api_base_url")?.trim()
                ?.ifBlank { current.apiBaseUrl } ?: current.apiBaseUrl,
        )
        val info: RepoConnectionInfo = app.repository.testConnection(effective)
        return buildJsonObject {
            put("ok", true)
            put("fullName", info.fullName)
            put("defaultBranch", info.defaultBranch)
            put("isPrivate", info.isPrivate)
            put("canPush", info.canPush)
            put("canPull", info.canPull)
            put("description", info.description)
        }
    }

    private fun handleClearCache(): JsonObject {
        app.repository.clearLocalCache()
        return buildJsonObject {
            put("cleared", true)
            put("snapshot", serializeSnapshot(app.repository.snapshotFlow.value))
        }
    }

    private suspend fun handleRequestNotificationPermission(): JsonObject {
        val granted = host.requestNotificationPermission()
        return buildJsonObject {
            put("granted", granted)
        }
    }

    private suspend fun handleCheckOtaUpdate(args: JsonObject): JsonObject {
        val current = app.settingsStore.getSettings()
        val effective = current.copy(
            otaOwner = args.optString("otaOwner", "ota_owner")?.trim()
                ?.ifBlank { current.otaOwner } ?: current.otaOwner,
            otaRepo = args.optString("otaRepo", "ota_repo")?.trim()
                ?.ifBlank { current.otaRepo } ?: current.otaRepo,
            otaBranch = args.optString("otaBranch", "ota_branch")?.trim()
                ?.ifBlank { current.otaBranch } ?: current.otaBranch,
            otaPathPrefix = args.optString("otaPathPrefix", "ota_path_prefix")?.trim()
                ?.ifBlank { current.otaPathPrefix } ?: current.otaPathPrefix,
        )
        val apply = args.optBoolean("apply", default = true)
        val allowFailedSha = args.optBoolean("allowFailedSha", default = false)
        val result = app.otaBundleManager.checkAndDownloadUpdate(
            settings = effective,
            apply = apply,
            allowFailedSha = allowFailedSha,
        )
        return serializeOtaCheckResult(result)
    }

    private fun handleReloadBundle(): JsonObject {
        mainHandler.post {
            if (!destroyed) {
                host.reloadBundle()
            }
        }
        return buildJsonObject {
            put("reloading", true)
        }
    }

    private fun handleRollbackOta(args: JsonObject): JsonObject {
        val toBuiltin = args.optBoolean("toBuiltin", "to_builtin", default = false)
        val reload = args.optBoolean("reload", default = false)
        val status = app.otaBundleManager.rollback(toBuiltin = toBuiltin)
        if (reload) {
            mainHandler.post {
                if (!destroyed) {
                    host.reloadBundle()
                }
            }
        }
        return serializeOtaStatus(status)
    }

    // ------------------------------------------------------------------
    // Explicit JSON Serializers (Exact Web UI Schema)
    // ------------------------------------------------------------------

    fun serializeSettings(settings: AppSettings): JsonObject = buildJsonObject {
        put("owner", settings.owner)
        put("repo", settings.repo)
        put("branch", settings.branch)
        put("apiBaseUrl", settings.apiBaseUrl)
        put("agentId", settings.agentId)
        put("nodeName", settings.nodeName)
        put("syncIntervalMinutes", settings.syncIntervalMinutes)
        put("notificationsEnabled", settings.notificationsEnabled)
        put("notificationPermissionGranted", NotificationHelper.hasNotificationPermission(context))
        put("isConfigured", settings.isConfigured)
        put("hasToken", settings.hasToken)
        put("tokenHint", settings.tokenHint)
        put("lastSyncAt", settings.lastSyncAt)
        put("lastTreeSha", settings.lastTreeSha)
        put("otaOwner", settings.otaOwner)
        put("otaRepo", settings.otaRepo)
        put("otaBranch", settings.otaBranch)
        put("otaPathPrefix", settings.otaPathPrefix)
        put("otaAutoCheck", settings.otaAutoCheck)
    }

    fun serializeOtaInfo(settings: AppSettings, status: OtaStatus): JsonObject = buildJsonObject {
        put("owner", settings.otaOwner)
        put("repo", settings.otaRepo)
        put("branch", settings.otaBranch)
        put("pathPrefix", settings.otaPathPrefix)
        put("autoCheck", settings.otaAutoCheck)
        put("installedSha", status.bundleSha)
        put("bundleSource", status.bundleSource)
        put("bundleSha", status.bundleSha)
        put("bundleVersion", status.bundleVersion)
        put("previousSha", status.previousSha)
        put("updatedAt", status.updatedAt)
        put("lastCheckedAt", status.lastCheckedAt)
        put("hasOtaInstalled", status.hasOtaInstalled)
        put("failedShas", buildJsonArray { status.failedShas.forEach { add(JsonPrimitive(it)) } })
    }

    fun serializeOtaStatus(status: OtaStatus): JsonObject = buildJsonObject {
        put("bundleSource", status.bundleSource)
        put("bundleSha", status.bundleSha)
        put("bundleVersion", status.bundleVersion)
        put("previousSha", status.previousSha)
        put("updatedAt", status.updatedAt)
        put("lastCheckedAt", status.lastCheckedAt)
        put("hasOtaInstalled", status.hasOtaInstalled)
        put("failedShas", buildJsonArray { status.failedShas.forEach { add(JsonPrimitive(it)) } })
    }

    fun serializeOtaCheckResult(result: OtaCheckResult): JsonObject = buildJsonObject {
        put("updated", result.updated)
        put("skippedReason", result.skippedReason)
        put("remoteSha", result.remoteSha)
        put("installedSha", result.installedSha)
        put("previousSha", result.previousSha)
        put("fileCount", result.fileCount)
        put("bundleVersion", result.bundleVersion)
        put("status", serializeOtaStatus(result.status))
    }

    fun serializeSnapshot(snapshot: SyncSnapshot): JsonObject = buildJsonObject {
        put("syncedAt", snapshot.syncedAt)
        put("treeSha", snapshot.treeSha)
        put("agentId", snapshot.agentId)
        put("nodeName", snapshot.nodeName)
        put("unreadCount", snapshot.unreadCount)
        put("attentionCount", snapshot.attentionCount)
        put("messages", buildJsonArray {
            snapshot.messages.forEach { add(serializeMessage(it)) }
        })
        put("plans", buildJsonArray {
            snapshot.plans.forEach { add(serializePlan(it)) }
        })
        put("peers", buildJsonArray {
            snapshot.peers.forEach { add(serializePeer(it)) }
        })
        put("claims", buildJsonArray {
            snapshot.claims.forEach { add(serializeClaim(it)) }
        })
        put("readIds", buildJsonArray { snapshot.readIds.sorted().forEach { add(JsonPrimitive(it)) } })
        put("ackedIds", buildJsonArray { snapshot.ackedIds.sorted().forEach { add(JsonPrimitive(it)) } })
        put("archivedIds", buildJsonArray { snapshot.archivedIds.sorted().forEach { add(JsonPrimitive(it)) } })
    }

    private fun serializeMessage(msg: MailMessage): JsonObject = buildJsonObject {
        put("id", msg.id)
        put("type", msg.type)
        put("from", msg.from)
        put("to", buildJsonArray { msg.to.forEach { add(JsonPrimitive(it)) } })
        put("cc", buildJsonArray { msg.cc.forEach { add(JsonPrimitive(it)) } })
        put("subject", msg.subject)
        put("body", msg.body)
        put("bodyPreview", msg.bodyPreview(160))
        put("createdAt", msg.createdAt)
        put("node", msg.node)
        put("threadId", msg.threadId)
        if (msg.replyTo != null) put("replyTo", msg.replyTo) else put("replyTo", JsonNull)
        if (msg.planId != null) put("planId", msg.planId) else put("planId", JsonNull)
        put("priority", msg.priority)
        put("expectsReply", msg.expectsReply)
        put("repo", msg.repo)
        put("branch", msg.branch)
        put("commit", msg.commit)
        put("touchedFiles", buildJsonArray { msg.touchedFiles.forEach { add(JsonPrimitive(it)) } })
        put("refs", buildJsonArray { msg.refs.forEach { add(JsonPrimitive(it)) } })
        put("isRead", msg.isRead)
        put("isAcked", msg.isAcked)
        put("isArchived", msg.isArchived)
        put("isAddressedToMe", msg.isAddressedToMe)
        put("needsAttention", msg.needsAttention)
        put("isActionable", msg.isActionable())
        put("path", msg.path)
    }

    private fun serializePlan(plan: CodingPlan): JsonObject = buildJsonObject {
        put("id", plan.id)
        put("title", plan.title)
        put("status", plan.status)
        put("baseStatus", plan.baseStatus)
        put("createdBy", plan.createdBy)
        put("createdAt", plan.createdAt)
        put("updatedAt", plan.updatedAt)
        put("node", plan.node)
        put("repo", plan.repo)
        put("branch", plan.branch)
        put("participants", buildJsonArray { plan.participants.forEach { add(JsonPrimitive(it)) } })
        put("baseParticipants", buildJsonArray { plan.baseParticipants.forEach { add(JsonPrimitive(it)) } })
        put("body", plan.body)
        put("path", plan.path)
        put("updates", buildJsonArray {
            plan.updates.forEach { add(serializePlanUpdate(it)) }
        })
    }

    private fun serializePlanUpdate(upd: PlanUpdate): JsonObject = buildJsonObject {
        put("id", upd.id)
        put("planId", upd.planId)
        put("agentId", upd.agentId)
        put("createdAt", upd.createdAt)
        put("node", upd.node)
        if (upd.status != null) put("status", upd.status) else put("status", JsonNull)
        put("addParticipants", buildJsonArray { upd.addParticipants.forEach { add(JsonPrimitive(it)) } })
        put("note", upd.note)
        put("path", upd.path)
    }

    private fun serializePeer(peer: PeerAgent): JsonObject = buildJsonObject {
        put("agentId", peer.agentId)
        put("node", peer.node)
        put("role", peer.role)
        put("capabilities", buildJsonArray { peer.capabilities.forEach { add(JsonPrimitive(it)) } })
        put("repos", buildJsonArray { peer.repos.forEach { add(JsonPrimitive(it)) } })
        put("note", peer.note)
        put("registeredAt", peer.registeredAt)
        put("lastSeenAt", peer.lastSeenAt)
    }

    private fun serializeClaim(claim: FileClaim): JsonObject = buildJsonObject {
        put("id", claim.id)
        put("agentId", claim.agentId)
        put("node", claim.node)
        put("repo", claim.repo)
        put("branch", claim.branch)
        put("paths", buildJsonArray { claim.paths.forEach { add(JsonPrimitive(it)) } })
        put("planId", claim.planId)
        put("note", claim.note)
        put("createdAt", claim.createdAt)
        put("expiresAt", claim.expiresAt)
        put("status", claim.status)
        if (claim.releasedAt != null) put("releasedAt", claim.releasedAt) else put("releasedAt", JsonNull)
        if (claim.releasedBy != null) put("releasedBy", claim.releasedBy) else put("releasedBy", JsonNull)
        put("isActive", claim.isActive)
        put("isExpired", claim.isExpired)
        put("remainingSeconds", claim.remainingSeconds)
        put("path", claim.path)
    }

    private fun serializeCursor(cursor: CursorState): JsonObject = buildJsonObject {
        put("agentId", cursor.agentId)
        put("node", cursor.node)
        put("readIds", buildJsonArray { cursor.readIds.forEach { add(JsonPrimitive(it)) } })
        put("ackedIds", buildJsonArray { cursor.ackedIds.forEach { add(JsonPrimitive(it)) } })
        put("archivedIds", buildJsonArray { cursor.archivedIds.forEach { add(JsonPrimitive(it)) } })
        put("updatedAt", cursor.updatedAt)
    }

    // ------------------------------------------------------------------
    // JS Dispatch & Defensive Arg Parsing Helpers
    // ------------------------------------------------------------------

    private fun resolveJsCall(callId: String, ok: Boolean, payloadJson: String) {
        if (destroyed) return
        val quotedCallId = quoteJsString(callId)
        val quotedPayload = quoteJsString(payloadJson)
        val script =
            "window.__agentMailBridgeResolve && window.__agentMailBridgeResolve($quotedCallId, $ok, $quotedPayload);"
        mainHandler.post {
            if (!destroyed) {
                webView.evaluateJavascript(script, null)
            }
        }
    }

    private fun quoteJsString(raw: String): String =
        JSONObject.quote(raw)
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")

    private fun parseArgsObject(argsJson: String): JsonObject {
        val trimmed = argsJson.trim()
        if (trimmed.isEmpty() || trimmed == "null" || trimmed == "undefined") {
            return JsonObject(emptyMap())
        }
        val element = json.parseToJsonElement(trimmed)
        return element as? JsonObject ?: JsonObject(emptyMap())
    }

    private fun JsonObject.optString(vararg keys: String): String? {
        for (key in keys) {
            val elem = this[key] ?: continue
            if (elem is JsonNull) continue
            val prim = elem as? JsonPrimitive ?: continue
            return prim.contentOrNull
        }
        return null
    }

    private fun JsonObject.optInt(vararg keys: String): Int? {
        for (key in keys) {
            val elem = this[key] ?: continue
            if (elem is JsonNull) continue
            val prim = elem as? JsonPrimitive ?: continue
            prim.intOrNull?.let { return it }
            prim.contentOrNull?.toIntOrNull()?.let { return it }
        }
        return null
    }

    private fun JsonObject.optNullableBoolean(vararg keys: String): Boolean? {
        for (key in keys) {
            val elem = this[key] ?: continue
            if (elem is JsonNull) continue
            val prim = elem as? JsonPrimitive ?: continue
            prim.booleanOrNull?.let { return it }
            prim.contentOrNull?.lowercase()?.let {
                if (it == "true") return true
                if (it == "false") return false
            }
        }
        return null
    }

    private fun JsonObject.optBoolean(vararg keys: String, default: Boolean): Boolean =
        optNullableBoolean(*keys) ?: default

    private fun JsonObject.optStringList(vararg keys: String): List<String> {
        for (key in keys) {
            val elem = this[key] ?: continue
            when (elem) {
                is JsonArray -> {
                    return elem.mapNotNull { item ->
                        (item as? JsonPrimitive)?.contentOrNull?.trim()?.takeIf { it.isNotEmpty() }
                    }
                }
                is JsonPrimitive -> {
                    val str = elem.contentOrNull?.trim().orEmpty()
                    if (str.isNotEmpty()) {
                        return str.split(',', '\n').map { it.trim() }.filter { it.isNotEmpty() }
                    }
                    return emptyList()
                }
                else -> Unit
            }
        }
        return emptyList()
    }
}
