package com.agentmail.android.data

import android.content.Context
import java.time.Instant
import java.util.Locale
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit

/**
 * High-level domain repository implementing the `PROTOCOL.md` v0.1 sync engine, CRDT G-Set cursor
 * merging, plan state derivation, and GitHub Contents API write operations.
 */
class MailRepository(
    private val settingsStore: SettingsStore,
    private val localCache: LocalCache,
    private val apiClient: GitHubApiClient = GitHubApiClient(),
    private val clock: () -> Instant = { Instant.now() },
    private val idGenerator: () -> String = { UlidGenerator.generateId() },
) {
    constructor(context: Context) : this(
        settingsStore = SettingsStore(context),
        localCache = LocalCache(context),
    )

    private val _snapshotFlow = MutableStateFlow(loadCachedSnapshot())

    /** Live stream of the current [SyncSnapshot], seeded immediately from offline cache. */
    val snapshotFlow: StateFlow<SyncSnapshot> = _snapshotFlow.asStateFlow()

    /**
     * Loads the cached [SyncSnapshot] synchronously for instant offline launch, re-evaluating claim
     * expiry countdowns against the current clock.
     */
    fun loadCachedSnapshot(): SyncSnapshot {
        val settings = settingsStore.getSettings()
        val cached = localCache.loadSnapshot() ?: return SyncSnapshot(
            agentId = settings.agentId,
            nodeName = settings.nodeName,
        )
        val now = clock()
        return cached.copy(
            claims = cached.claims.map { it.evaluate(now) },
        )
    }

    /** Clears on-device blob/snapshot cache and sync cursors (e.g., when switching repositories). */
    fun clearLocalCache() {
        localCache.clear()
        settingsStore.clearSyncState()
        val settings = settingsStore.getSettings()
        _snapshotFlow.value = SyncSnapshot(
            agentId = settings.agentId,
            nodeName = settings.nodeName,
        )
    }

    /** Tests GitHub connectivity and returns repository metadata/permissions. */
    suspend fun testConnection(settings: AppSettings = settingsStore.getSettings()): RepoConnectionInfo =
        apiClient.testConnection(settings)

    /**
     * Runs an incremental sync against GitHub:
     * 1. Conditional `GET /git/trees/{branch}?recursive=1` with `If-None-Match`.
     * 2. Downloads only missing blob SHAs in parallel (max 6 concurrent requests).
     * 3. Rebuilds [SyncSnapshot] with CRDT cursor union, derived plan state, and active claims.
     * 4. Identifies newly arrived unread actionable messages not yet in `settings.notifiedIds`.
     */
    suspend fun syncNow(forceFullRebuild: Boolean = false): SyncResult {
        val settings = settingsStore.getSettings()
        check(settings.isConfigured) {
            "GitHub owner, repository, and token must be configured before syncing"
        }

        val wasInitialSync = settings.lastSyncAt.isBlank() && localCache.getTreeIndex().isEmpty()
        val etag = if (forceFullRebuild) null else settings.lastTreeEtag.ifBlank { null }

        return when (val treeResult = apiClient.fetchTree(settings, etag = etag)) {
            is TreeFetchResult.NotModified -> {
                val nowIso = utcNowIso(clock())
                val treeIndex = localCache.getTreeIndex()
                val snapshot = if (treeIndex.isNotEmpty()) {
                    rebuildSnapshotFromCache(
                        treeIndex = treeIndex,
                        settings = settings,
                        syncedAt = nowIso,
                        treeSha = settings.lastTreeSha,
                    )
                } else {
                    loadCachedSnapshot().copy(
                        agentId = settings.agentId,
                        nodeName = settings.nodeName,
                        syncedAt = nowIso,
                    )
                }
                localCache.saveSnapshot(snapshot)
                settingsStore.updateSyncState(
                    lastSyncAt = nowIso,
                    lastTreeSha = settings.lastTreeSha,
                    lastTreeEtag = settings.lastTreeEtag,
                )
                _snapshotFlow.value = snapshot
                SyncResult(
                    snapshot = snapshot,
                    notModified = true,
                    fetchedBlobCount = 0,
                    newActionableMessages = emptyList(),
                    isInitialSync = false,
                )
            }

            is TreeFetchResult.EmptyRepository -> {
                val nowIso = utcNowIso(clock())
                val emptySnapshot = SyncSnapshot(
                    agentId = settings.agentId,
                    nodeName = settings.nodeName,
                    syncedAt = nowIso,
                    treeSha = "",
                )
                localCache.saveTreeIndex(emptyMap())
                localCache.saveSnapshot(emptySnapshot)
                settingsStore.updateSyncState(lastSyncAt = nowIso, lastTreeSha = "", lastTreeEtag = "")
                _snapshotFlow.value = emptySnapshot
                SyncResult(
                    snapshot = emptySnapshot,
                    notModified = false,
                    fetchedBlobCount = 0,
                    newActionableMessages = emptyList(),
                    isInitialSync = wasInitialSync,
                )
            }

            is TreeFetchResult.Updated -> {
                val relevantEntries = treeResult.entries.filter { entry ->
                    entry.type == "blob" && entry.sha.isNotBlank() && isProtocolPath(entry.path)
                }
                val newTreeIndex = LinkedHashMap<String, String>(relevantEntries.size)
                for (entry in relevantEntries) {
                    newTreeIndex[entry.path] = entry.sha
                }

                val missingShas = newTreeIndex.values
                    .distinct()
                    .filter { sha -> !localCache.hasBlob(sha) }

                if (missingShas.isNotEmpty()) {
                    val semaphore = Semaphore(MAX_CONCURRENT_BLOB_FETCHES)
                    coroutineScope {
                        missingShas.map { sha ->
                            async {
                                semaphore.withPermit {
                                    val content = apiClient.fetchBlob(settings, sha)
                                    localCache.putBlob(sha, content)
                                }
                            }
                        }.awaitAll()
                    }
                }

                localCache.saveTreeIndex(newTreeIndex)
                localCache.pruneUnusedBlobs(newTreeIndex.values.toSet())

                val nowIso = utcNowIso(clock())
                val snapshot = rebuildSnapshotFromCache(
                    treeIndex = newTreeIndex,
                    settings = settings,
                    syncedAt = nowIso,
                    treeSha = treeResult.treeSha,
                )

                val newActionable = snapshot.messages.filter { msg ->
                    !msg.isArchived &&
                        !msg.isRead &&
                        !msg.isAcked &&
                        msg.from != settings.agentId &&
                        msg.isAddressedToMe &&
                        msg.isActionable() &&
                        msg.id !in settings.notifiedIds
                }

                localCache.saveSnapshot(snapshot)
                settingsStore.updateSyncState(
                    lastSyncAt = nowIso,
                    lastTreeSha = treeResult.treeSha,
                    lastTreeEtag = treeResult.etag.orEmpty(),
                )
                _snapshotFlow.value = snapshot

                SyncResult(
                    snapshot = snapshot,
                    notModified = false,
                    fetchedBlobCount = missingShas.size,
                    newActionableMessages = newActionable,
                    isInitialSync = wasInitialSync,
                )
            }
        }
    }

    /**
     * Writes an immutable message file `messages/{id}_{from}_{typeSlug}.md` via GitHub Contents API,
     * applying `replyTo` inheritance (`threadId`, `planId`, `subject`, `to`) matching `store.py`,
     * and updates the local cache immediately.
     */
    suspend fun sendMessage(
        to: List<String> = emptyList(),
        subject: String = "",
        body: String,
        type: String = "note",
        cc: List<String> = emptyList(),
        planId: String? = null,
        threadId: String? = null,
        replyTo: String? = null,
        priority: String = "normal",
        expectsReply: Boolean = false,
        repo: String = "",
        branch: String = "",
        commit: String = "",
        touchedFiles: List<String> = emptyList(),
        refs: List<String> = emptyList(),
    ): MailMessage {
        val settings = requireConfiguredSettings()
        require(type in MESSAGE_TYPES) { "Invalid message type '$type'; expected one of $MESSAGE_TYPES" }
        require(priority in PRIORITIES) { "Invalid priority '$priority'; expected one of $PRIORITIES" }

        // Limit the alias to explicit recipient fields. Never expand a parent,
        // a file path, a plan participant, a reference or an existing message.
        fun recipients(values: List<String>): List<String> {
            val names = normalizeList(values)
            if ("@all" !in names) return names
            require(replyTo.isNullOrBlank()) { "回复不能使用 @all，请指定收件人" }
            return names.map { if (it == "@all") "all" else it }.distinct()
        }
        var resolvedTo = recipients(to)
        val resolvedCc = recipients(cc)
        var resolvedReplyTo: String? = null
        var resolvedThreadId = threadId?.trim()?.ifBlank { null }
        var resolvedPlanId = planId?.trim()?.ifBlank { null }
        var resolvedSubject = subject.trim()

        if (!replyTo.isNullOrBlank()) {
            val parent = resolveMessageFromSnapshot(replyTo)
                ?: throw IllegalArgumentException("Parent message not found for replyTo='$replyTo'")
            resolvedReplyTo = parent.id
            if (resolvedThreadId == null) {
                resolvedThreadId = parent.threadId.ifBlank { parent.id }
            }
            if (resolvedPlanId == null && !parent.planId.isNullOrBlank()) {
                resolvedPlanId = parent.planId
            }
            if (resolvedSubject.isBlank()) {
                resolvedSubject = if (parent.subject.lowercase(Locale.ROOT).startsWith("re:")) {
                    parent.subject
                } else {
                    "Re: ${parent.subject}"
                }
            }
            if (resolvedTo.isEmpty() && parent.from.isNotBlank()) {
                require(parent.from.trim() != "@all") { "原发件人地址无效，请指定收件人" }
                resolvedTo = listOf(parent.from)
            }
        }

        require(resolvedTo.isNotEmpty()) { "At least one recipient in 'to' is required" }
        require(resolvedSubject.isNotBlank()) { "Message subject must be non-empty" }

        val msgId = idGenerator()
        val finalThreadId = resolvedThreadId ?: msgId
        val fromAgent = settings.agentId.trim()
        val nodeName = settings.nodeName.trim().ifBlank { AppSettings.DEFAULT_NODE_NAME }
        val safeFrom = UlidGenerator.sanitizeToken(fromAgent)
        val safeType = UlidGenerator.sanitizeToken(type)
        val path = "messages/${msgId}_${safeFrom}_${safeType}.md"

        val message = MailMessage(
            id = msgId,
            type = type,
            from = fromAgent,
            to = resolvedTo,
            cc = resolvedCc,
            subject = resolvedSubject,
            body = body,
            createdAt = utcNowIso(clock()),
            node = nodeName,
            threadId = finalThreadId,
            replyTo = resolvedReplyTo,
            planId = resolvedPlanId,
            priority = priority,
            expectsReply = expectsReply,
            repo = repo.trim().trimEnd('/'),
            branch = branch.trim(),
            commit = commit.trim(),
            touchedFiles = normalizeList(touchedFiles),
            refs = normalizeList(refs),
            path = path,
        )

        val content = FrontmatterCodec.dumpFrontmatter(message.toFrontmatter(), message.body)
        val putResult = apiClient.putFile(
            settings = settings,
            path = path,
            contentUtf8 = content,
            commitMessage = "agent-mail: ${message.type} from ${message.from} (${message.id})",
            existingSha = null,
        )

        val updatedSnapshot = commitLocalMutation(settings, path, content, putResult.contentSha)
        return updatedSnapshot.messageById(msgId) ?: message
    }

    /**
     * Updates this node's CRDT G-Set cursor file `cursors/{agent}__{node}.json`, retrying once on
     * HTTP `409` SHA conflict, and updates the local cache immediately.
     */
    suspend fun markMessages(
        msgIds: Collection<String>,
        read: Boolean = true,
        ack: Boolean = false,
        archive: Boolean = false,
    ): CursorState {
        val settings = requireConfiguredSettings()
        val cleanIds = msgIds.map { it.trim() }.filter { it.isNotEmpty() }.distinct()
        require(cleanIds.isNotEmpty()) { "At least one message ID is required" }

        val agentId = settings.agentId.trim()
        val nodeName = settings.nodeName.trim().ifBlank { AppSettings.DEFAULT_NODE_NAME }
        val safeAgent = UlidGenerator.sanitizeToken(agentId)
        val safeNode = UlidGenerator.sanitizeToken(nodeName, fallback = AppSettings.DEFAULT_NODE_NAME)
        val path = "cursors/${safeAgent}__${safeNode}.json"

        var lastConflict: GitHubConflictException? = null
        for (attempt in 0..1) {
            val existing = apiClient.getFileShaAndContent(settings, path)
            val baseCursor = existing?.content?.let { raw ->
                runCatching { protocolJson.decodeFromString<CursorState>(raw) }.getOrNull()
            } ?: CursorState(agentId = agentId, node = nodeName)

            val readSet = baseCursor.readIds.toMutableSet()
            val ackedSet = baseCursor.ackedIds.toMutableSet()
            val archivedSet = baseCursor.archivedIds.toMutableSet()

            for (id in cleanIds) {
                if (read || ack) readSet.add(id)
                if (ack) ackedSet.add(id)
                if (archive) archivedSet.add(id)
            }

            val merged = CursorState(
                agentId = agentId,
                node = nodeName,
                readIds = readSet.sorted(),
                ackedIds = ackedSet.sorted(),
                archivedIds = archivedSet.sorted(),
                updatedAt = utcNowIso(clock()),
            )
            val payload = merged.toProtocolJson()

            try {
                val putResult = apiClient.putFile(
                    settings = settings,
                    path = path,
                    contentUtf8 = payload,
                    commitMessage = "agent-mail: update cursor ${safeAgent}__${safeNode}",
                    existingSha = existing?.sha,
                )
                commitLocalMutation(settings, path, payload, putResult.contentSha)
                return merged
            } catch (conflict: GitHubConflictException) {
                lastConflict = conflict
                if (attempt == 1) throw conflict
            }
        }
        throw lastConflict ?: IllegalStateException("Cursor update failed unexpectedly")
    }

    /**
     * Creates a new shared coding plan at `plans/{planId}/plan.md`.
     */
    suspend fun createPlan(
        title: String,
        planId: String? = null,
        body: String = "",
        repo: String = "",
        branch: String = "",
        participants: List<String> = emptyList(),
        status: String = "active",
    ): CodingPlan {
        val settings = requireConfiguredSettings()
        val cleanTitle = title.trim()
        require(cleanTitle.isNotEmpty()) { "Plan title must be non-empty" }
        require(status in PLAN_STATUSES) { "Invalid plan status '$status'; expected one of $PLAN_STATUSES" }

        val resolvedId = if (!planId.isNullOrBlank()) {
            UlidGenerator.sanitizeToken(planId, fallback = "", maxLen = 80).also {
                require(it.isNotEmpty()) { "Invalid planId '$planId'" }
            }
        } else {
            UlidGenerator.sanitizeToken(
                cleanTitle,
                fallback = idGenerator().lowercase(Locale.ROOT),
                maxLen = 48,
            )
        }

        val creator = settings.agentId.trim()
        val nodeName = settings.nodeName.trim().ifBlank { AppSettings.DEFAULT_NODE_NAME }
        val partList = normalizeList(participants).toMutableList()
        if (creator !in partList) {
            partList.add(0, creator)
        }

        val nowIso = utcNowIso(clock())
        val path = "plans/$resolvedId/plan.md"
        val plan = CodingPlan(
            id = resolvedId,
            title = cleanTitle,
            baseStatus = status,
            status = status,
            createdBy = creator,
            createdAt = nowIso,
            updatedAt = nowIso,
            node = nodeName,
            repo = repo.trim().trimEnd('/'),
            branch = branch.trim(),
            baseParticipants = partList,
            participants = partList,
            body = body,
            path = path,
        )

        val content = FrontmatterCodec.dumpFrontmatter(plan.toBaseFrontmatter(), plan.body)
        val putResult = apiClient.putFile(
            settings = settings,
            path = path,
            contentUtf8 = content,
            commitMessage = "agent-mail: create plan $resolvedId",
            existingSha = null,
        )

        val updatedSnapshot = commitLocalMutation(settings, path, content, putResult.contentSha)
        return updatedSnapshot.planById(resolvedId) ?: plan
    }

    /**
     * Appends a conflict-free plan update at `plans/{planId}/updates/{id}_{agent}.md`.
     */
    suspend fun postPlanUpdate(
        planId: String,
        note: String = "",
        status: String? = null,
        addParticipants: List<String> = emptyList(),
    ): PlanUpdate {
        val settings = requireConfiguredSettings()
        val cleanPlanId = planId.trim()
        require(cleanPlanId.isNotEmpty()) { "planId must be non-empty" }
        if (status != null) {
            require(status in PLAN_STATUSES) {
                "Invalid plan status '$status'; expected one of $PLAN_STATUSES"
            }
        }
        val cleanNote = note.trim()
        val cleanParticipants = normalizeList(addParticipants)
        require(cleanNote.isNotEmpty() || status != null || cleanParticipants.isNotEmpty()) {
            "Plan update must provide at least one of note, status, or addParticipants"
        }

        val agentId = settings.agentId.trim()
        val nodeName = settings.nodeName.trim().ifBlank { AppSettings.DEFAULT_NODE_NAME }
        val updateId = idGenerator()
        val safeAgent = UlidGenerator.sanitizeToken(agentId)
        val path = "plans/$cleanPlanId/updates/${updateId}_${safeAgent}.md"

        val update = PlanUpdate(
            id = updateId,
            planId = cleanPlanId,
            agentId = agentId,
            createdAt = utcNowIso(clock()),
            node = nodeName,
            status = status,
            addParticipants = cleanParticipants,
            note = cleanNote,
            path = path,
        )

        val content = FrontmatterCodec.dumpFrontmatter(update.toFrontmatter(), update.note)
        val putResult = apiClient.putFile(
            settings = settings,
            path = path,
            contentUtf8 = content,
            commitMessage = "agent-mail: update plan $cleanPlanId ($updateId)",
            existingSha = null,
        )

        commitLocalMutation(settings, path, content, putResult.contentSha)
        return update
    }

    /**
     * Registers or refreshes this agent-node's presence at `registry/{agent}__{node}.json`,
     * preserving the original `registered_at` timestamp per `PROTOCOL.md` §4.
     */
    suspend fun registerPresence(
        role: String = "human",
        capabilities: List<String> = listOf("review", "decisions", "mobile"),
        note: String = "",
        repos: List<String> = emptyList(),
    ): PeerAgent {
        val settings = requireConfiguredSettings()
        val agentId = settings.agentId.trim()
        val nodeName = settings.nodeName.trim().ifBlank { AppSettings.DEFAULT_NODE_NAME }
        val safeAgent = UlidGenerator.sanitizeToken(agentId)
        val safeNode = UlidGenerator.sanitizeToken(nodeName, fallback = AppSettings.DEFAULT_NODE_NAME)
        val path = "registry/${safeAgent}__${safeNode}.json"

        for (attempt in 0..1) {
            val existing = apiClient.getFileShaAndContent(settings, path)
            val prev = existing?.content?.let { raw ->
                runCatching { protocolJson.decodeFromString<PeerAgent>(raw) }.getOrNull()
            }
            val nowIso = utcNowIso(clock())
            val peer = PeerAgent(
                agentId = agentId,
                node = nodeName,
                role = role.trim(),
                capabilities = normalizeList(capabilities),
                repos = normalizeList(repos).map { it.trimEnd('/') },
                note = note.trim(),
                registeredAt = prev?.registeredAt?.ifBlank { nowIso } ?: nowIso,
                lastSeenAt = nowIso,
            )
            val payload = peer.toProtocolJson()
            try {
                val putResult = apiClient.putFile(
                    settings = settings,
                    path = path,
                    contentUtf8 = payload,
                    commitMessage = "agent-mail: register ${safeAgent}__${safeNode}",
                    existingSha = existing?.sha,
                )
                commitLocalMutation(settings, path, payload, putResult.contentSha)
                return peer
            } catch (conflict: GitHubConflictException) {
                if (attempt == 1) throw conflict
            }
        }
        error("Presence registration failed unexpectedly")
    }

    /**
     * Releases an advisory file claim at `claims/{claimId}__{owner}.json` using its latest SHA.
     */
    suspend fun releaseClaim(claim: FileClaim): FileClaim {
        val settings = requireConfiguredSettings()
        val safeOwner = UlidGenerator.sanitizeToken(claim.agentId)
        val path = claim.path.ifBlank { "claims/${claim.id}__${safeOwner}.json" }

        for (attempt in 0..1) {
            val latest = apiClient.getFileShaAndContent(settings, path)
                ?: throw GitHubNotFoundException("Claim file not found: $path")
            val current = runCatching {
                protocolJson.decodeFromString<FileClaim>(latest.content)
            }.getOrDefault(claim)

            val now = clock()
            val updated = current.copy(
                status = "released",
                releasedAt = utcNowIso(now),
                releasedBy = settings.agentId.trim(),
                path = path,
            ).evaluate(now)
            val payload = updated.toProtocolJson(now)

            try {
                val putResult = apiClient.putFile(
                    settings = settings,
                    path = path,
                    contentUtf8 = payload,
                    commitMessage = "agent-mail: release claim ${claim.id}",
                    existingSha = latest.sha,
                )
                commitLocalMutation(settings, path, payload, putResult.contentSha)
                return updated
            } catch (conflict: GitHubConflictException) {
                if (attempt == 1) throw conflict
            }
        }
        error("Claim release failed unexpectedly")
    }

    /**
     * Helper for reply UI composers to pre-fill sensible reply recipients (parent sender +
     * other recipients, excluding [currentAgent]).
     */
    fun inheritReplyRecipients(
        parent: MailMessage,
        currentAgent: String = settingsStore.getSettings().agentId,
    ): List<String> {
        val recipients = mutableListOf<String>()
        val seen = mutableSetOf<String>()
        val candidates = listOf(parent.from) + parent.to
        for (candidate in candidates) {
            val cleaned = candidate.trim()
            if (cleaned.isEmpty() || cleaned == currentAgent || cleaned in seen) continue
            seen.add(cleaned)
            recipients.add(cleaned)
        }
        if (recipients.isEmpty() && parent.from.isNotBlank()) {
            recipients.add(parent.from)
        }
        return recipients
    }

    // ------------------------------------------------------------------
    // Snapshot materialization & protocol state derivation
    // ------------------------------------------------------------------

    private fun rebuildSnapshotFromCache(
        treeIndex: Map<String, String>,
        settings: AppSettings,
        syncedAt: String,
        treeSha: String,
    ): SyncSnapshot {
        val now = clock()
        val agentId = settings.agentId.trim().ifBlank { AppSettings.DEFAULT_AGENT_ID }
        val nodeName = settings.nodeName.trim().ifBlank { AppSettings.DEFAULT_NODE_NAME }

        // 1. Parse and derive plans (plans/<plan_id>/plan.md + plans/<plan_id>/updates/*.md)
        val basePlans = LinkedHashMap<String, CodingPlan>()
        val planUpdatesByPlanId = LinkedHashMap<String, MutableList<PlanUpdate>>()

        for ((path, sha) in treeIndex) {
            if (!path.startsWith("plans/")) continue
            val segments = path.split('/')
            when {
                segments.size == 3 && segments[2] == "plan.md" -> {
                    val dirPlanId = segments[1]
                    val content = localCache.getBlob(sha) ?: continue
                    val parsed = FrontmatterCodec.parseFrontmatter(content)
                    val plan = CodingPlan.fromFrontmatter(
                        data = parsed.meta,
                        body = parsed.body,
                        fallbackId = dirPlanId,
                        path = path,
                    )
                    basePlans[dirPlanId] = plan
                }
                segments.size == 4 && segments[2] == "updates" && segments[3].endsWith(".md") -> {
                    val dirPlanId = segments[1]
                    val content = localCache.getBlob(sha) ?: continue
                    val parsed = FrontmatterCodec.parseFrontmatter(content)
                    val update = PlanUpdate.fromFrontmatter(
                        data = parsed.meta,
                        note = parsed.body.trim(),
                        path = path,
                    )
                    planUpdatesByPlanId.getOrPut(dirPlanId) { mutableListOf() }.add(update)
                }
            }
        }

        val derivedPlans = basePlans.map { (dirPlanId, base) ->
            val sortedUpdates = planUpdatesByPlanId[dirPlanId]
                .orEmpty()
                .sortedWith(compareBy<PlanUpdate> { it.id }.thenBy { it.createdAt })

            var effectiveStatus = base.baseStatus
            val participants = base.baseParticipants.toMutableList()
            if (base.createdBy.isNotBlank() && base.createdBy !in participants) {
                participants.add(0, base.createdBy)
            }
            var updatedAt = base.updatedAt.ifBlank { base.createdAt }

            for (upd in sortedUpdates) {
                if (!upd.status.isNullOrBlank()) {
                    effectiveStatus = upd.status
                }
                for (participant in upd.addParticipants) {
                    if (participant.isNotBlank() && participant !in participants) {
                        participants.add(participant)
                    }
                }
                if (upd.createdAt.isNotBlank() && upd.createdAt > updatedAt) {
                    updatedAt = upd.createdAt
                }
            }

            base.copy(
                status = effectiveStatus,
                participants = participants,
                updatedAt = updatedAt,
                updates = sortedUpdates,
            )
        }.sortedByDescending { it.updatedAt }

        val agentPlanIds = derivedPlans
            .filter { agentId in it.participants }
            .map { it.id }
            .toSet()

        // 2. Merge CRDT G-Set cursors across all cursors/<safe_agent>__*.json
        val safeAgent = UlidGenerator.sanitizeToken(agentId)
        val cursorPrefix = "cursors/${safeAgent}__"
        val readIds = mutableSetOf<String>()
        val ackedIds = mutableSetOf<String>()
        val archivedIds = mutableSetOf<String>()

        for ((path, sha) in treeIndex) {
            if (!path.startsWith(cursorPrefix) || !path.endsWith(".json")) continue
            if (path.removePrefix("cursors/").contains('/')) continue
            val content = localCache.getBlob(sha) ?: continue
            val state = runCatching {
                protocolJson.decodeFromString<CursorState>(content)
            }.getOrNull() ?: continue

            if (state.agentId.isNotBlank() &&
                state.agentId != agentId &&
                UlidGenerator.sanitizeToken(state.agentId) != safeAgent
            ) {
                continue
            }
            readIds.addAll(state.readIds)
            ackedIds.addAll(state.ackedIds)
            archivedIds.addAll(state.archivedIds)
        }
        // Protocol §8 invariant: acking always implies read in merged state
        readIds.addAll(ackedIds)

        // 3. Parse and enrich messages (messages/*.md)
        val messages = mutableListOf<MailMessage>()
        for ((path, sha) in treeIndex) {
            if (!path.startsWith("messages/") || !path.endsWith(".md")) continue
            if (path.removePrefix("messages/").contains('/')) continue
            val content = localCache.getBlob(sha) ?: continue
            val parsed = FrontmatterCodec.parseFrontmatter(content)
            val rawMsg = MailMessage.fromFrontmatter(parsed.meta, parsed.body, path = path)
            if (rawMsg.id.isBlank()) continue

            val allRecipients = rawMsg.to.toSet() + rawMsg.cc.toSet()
            val explicitInTo = agentId in rawMsg.to
            val isAddressedToMe = if (rawMsg.from == agentId) {
                explicitInTo
            } else {
                agentId in allRecipients ||
                    "all" in allRecipients ||
                    "*" in allRecipients ||
                    allRecipients.any { recipient ->
                        (recipient.startsWith("@plan:") && recipient.removePrefix("@plan:") in agentPlanIds) ||
                            (recipient == "@plan" && rawMsg.planId != null && rawMsg.planId in agentPlanIds)
                    }
            }

            val isRead = if (rawMsg.from == agentId && !explicitInTo) {
                true
            } else {
                rawMsg.id in readIds
            }
            val isAcked = rawMsg.id in ackedIds
            val isArchived = rawMsg.id in archivedIds
            val needsAttention = !isArchived &&
                isAddressedToMe &&
                (!isRead || ((rawMsg.expectsReply || rawMsg.type in ACTIONABLE_TYPES) && !isAcked))

            messages.add(
                rawMsg.copy(
                    isRead = isRead,
                    isAcked = isAcked,
                    isArchived = isArchived,
                    isAddressedToMe = isAddressedToMe,
                    needsAttention = needsAttention,
                ),
            )
        }
        messages.sortWith(compareByDescending<MailMessage> { it.id }.thenByDescending { it.createdAt })

        // 4. Parse peers (registry/*.json)
        val peers = mutableListOf<PeerAgent>()
        for ((path, sha) in treeIndex) {
            if (!path.startsWith("registry/") || !path.endsWith(".json")) continue
            if (path.removePrefix("registry/").contains('/')) continue
            val content = localCache.getBlob(sha) ?: continue
            val peer = runCatching {
                protocolJson.decodeFromString<PeerAgent>(content)
            }.getOrNull() ?: continue
            peers.add(peer)
        }
        peers.sortWith(compareBy<PeerAgent> { it.agentId }.thenBy { it.node })

        // 5. Parse and evaluate claims (claims/*.json)
        val claims = mutableListOf<FileClaim>()
        for ((path, sha) in treeIndex) {
            if (!path.startsWith("claims/") || !path.endsWith(".json")) continue
            if (path.removePrefix("claims/").contains('/')) continue
            val content = localCache.getBlob(sha) ?: continue
            val claim = runCatching {
                protocolJson.decodeFromString<FileClaim>(content)
            }.getOrNull() ?: continue
            claims.add(claim.copy(path = path).evaluate(now))
        }
        claims.sortByDescending { it.createdAt }

        return SyncSnapshot(
            agentId = agentId,
            nodeName = nodeName,
            syncedAt = syncedAt,
            treeSha = treeSha,
            messages = messages,
            plans = derivedPlans,
            peers = peers,
            claims = claims,
            readIds = readIds.toSet(),
            ackedIds = ackedIds.toSet(),
            archivedIds = archivedIds.toSet(),
        )
    }

    private fun commitLocalMutation(
        settings: AppSettings,
        path: String,
        content: String,
        contentSha: String,
    ): SyncSnapshot {
        val effectiveSha = contentSha.ifBlank { "local-${idGenerator()}" }
        localCache.putBlob(effectiveSha, content)
        val updatedIndex = localCache.getTreeIndex().toMutableMap()
        updatedIndex[path] = effectiveSha
        localCache.saveTreeIndex(updatedIndex)

        val nowIso = utcNowIso(clock())
        val snapshot = rebuildSnapshotFromCache(
            treeIndex = updatedIndex,
            settings = settings,
            syncedAt = nowIso,
            treeSha = settings.lastTreeSha,
        )
        localCache.saveSnapshot(snapshot)
        // Clear cached tree ETag so the next sync observes our newly pushed commit cleanly.
        settingsStore.updateSyncState(
            lastSyncAt = nowIso,
            lastTreeSha = settings.lastTreeSha,
            lastTreeEtag = "",
        )
        _snapshotFlow.value = snapshot
        return snapshot
    }

    private fun resolveMessageFromSnapshot(query: String): MailMessage? {
        val clean = query.trim().uppercase(Locale.ROOT)
        if (clean.isEmpty()) return null
        val messages = _snapshotFlow.value.messages
        val exact = messages.firstOrNull { it.id.uppercase(Locale.ROOT) == clean }
        if (exact != null) return exact
        val prefixMatches = messages.filter { it.id.uppercase(Locale.ROOT).startsWith(clean) }
        return if (prefixMatches.size == 1) prefixMatches.first() else null
    }

    private fun requireConfiguredSettings(): AppSettings {
        val settings = settingsStore.getSettings()
        check(settings.isConfigured) {
            "GitHub repository and token must be configured in Settings"
        }
        return settings
    }

    private fun normalizeList(values: List<String>): List<String> {
        val result = mutableListOf<String>()
        val seen = mutableSetOf<String>()
        for (raw in values) {
            for (part in raw.split(',')) {
                val cleaned = part.trim()
                if (cleaned.isNotEmpty() && cleaned !in seen) {
                    seen.add(cleaned)
                    result.add(cleaned)
                }
            }
        }
        return result
    }

    private fun isProtocolPath(path: String): Boolean {
        val segments = path.split('/')
        return when {
            segments.size == 2 && segments[0] == "messages" && segments[1].endsWith(".md") -> true
            segments.size == 2 && segments[0] == "cursors" && segments[1].endsWith(".json") -> true
            segments.size == 2 && segments[0] == "registry" && segments[1].endsWith(".json") -> true
            segments.size == 2 && segments[0] == "claims" && segments[1].endsWith(".json") -> true
            segments.size == 3 && segments[0] == "plans" && segments[2] == "plan.md" -> true
            segments.size == 4 && segments[0] == "plans" && segments[2] == "updates" && segments[3].endsWith(".md") -> true
            else -> false
        }
    }

    companion object {
        private const val MAX_CONCURRENT_BLOB_FETCHES = 6
    }
}
