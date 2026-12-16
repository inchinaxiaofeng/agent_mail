package com.agentmail.android.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.agentmail.android.AgentMailApp
import com.agentmail.android.data.AppSettings
import com.agentmail.android.data.CodingPlan
import com.agentmail.android.data.FileClaim
import com.agentmail.android.data.MailMessage
import com.agentmail.android.data.MailViewFilter
import com.agentmail.android.data.RepoConnectionInfo
import com.agentmail.android.data.SyncSnapshot
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

sealed interface ConnectionTestResult {
    data class Success(val info: RepoConnectionInfo) : ConnectionTestResult
    data class Failure(val message: String) : ConnectionTestResult
}

/**
 * Shared application-scoped ViewModel driving Mail, Plans, Peers & Claims, and Settings screens.
 */
class MailViewModel(application: Application) : AndroidViewModel(application) {

    private val app: AgentMailApp = application as AgentMailApp
    private val repository = app.repository
    private val settingsStore = app.settingsStore

    val snapshot: StateFlow<SyncSnapshot> = repository.snapshotFlow
    val settings: StateFlow<AppSettings> = settingsStore.settingsFlow

    private val _isSyncing = MutableStateFlow(false)
    val isSyncing: StateFlow<Boolean> = _isSyncing.asStateFlow()

    private val _isSending = MutableStateFlow(false)
    val isSending: StateFlow<Boolean> = _isSending.asStateFlow()

    private val _isTestingConnection = MutableStateFlow(false)
    val isTestingConnection: StateFlow<Boolean> = _isTestingConnection.asStateFlow()

    private val _connectionTestResult = MutableStateFlow<ConnectionTestResult?>(null)
    val connectionTestResult: StateFlow<ConnectionTestResult?> = _connectionTestResult.asStateFlow()

    private val _errorMessage = MutableStateFlow<String?>(null)
    val errorMessage: StateFlow<String?> = _errorMessage.asStateFlow()

    private val _snackbarMessage = MutableStateFlow<String?>(null)
    val snackbarMessage: StateFlow<String?> = _snackbarMessage.asStateFlow()

    private val _selectedFilter = MutableStateFlow(MailViewFilter.ATTENTION)
    val selectedFilter: StateFlow<MailViewFilter> = _selectedFilter.asStateFlow()

    private val _searchQuery = MutableStateFlow("")
    val searchQuery: StateFlow<String> = _searchQuery.asStateFlow()

    private val _planFilter = MutableStateFlow<String?>(null)
    val planFilter: StateFlow<String?> = _planFilter.asStateFlow()

    init {
        if (settings.value.isConfigured) {
            syncNow(silent = true)
        }
    }

    fun setFilter(filter: MailViewFilter) {
        _selectedFilter.value = filter
    }

    fun setSearchQuery(query: String) {
        _searchQuery.value = query
    }

    fun setPlanFilter(planId: String?) {
        _planFilter.value = planId?.trim()?.ifBlank { null }
    }

    fun clearError() {
        _errorMessage.value = null
    }

    fun consumeSnackbar() {
        _snackbarMessage.value = null
    }

    fun clearConnectionTestResult() {
        _connectionTestResult.value = null
    }

    fun inheritReplyRecipients(parent: MailMessage): List<String> =
        repository.inheritReplyRecipients(parent, settings.value.agentId)

    /** Returns suggested recipients: standard agents, discovered peers, and active `@plan:<id>` tags. */
    fun recipientSuggestions(): List<String> {
        val current = snapshot.value
        val result = linkedSetOf("agy", "cc", "codex", "human", "all")
        current.peers.forEach { peer ->
            if (peer.agentId.isNotBlank()) result.add(peer.agentId)
        }
        current.activePlans.forEach { plan ->
            result.add("@plan:${plan.id}")
        }
        return result.toList()
    }

    fun syncNow(forceFullRebuild: Boolean = false, silent: Boolean = false) {
        if (!settings.value.isConfigured) {
            if (!silent) {
                _snackbarMessage.value = "Configure GitHub owner, repo, and PAT in Settings first"
            }
            return
        }
        if (_isSyncing.value) return

        viewModelScope.launch {
            _isSyncing.value = true
            _errorMessage.value = null
            try {
                val result = repository.syncNow(forceFullRebuild = forceFullRebuild)
                if (result.newActionableMessages.isNotEmpty()) {
                    settingsStore.addNotifiedIds(result.newActionableMessages.map { it.id })
                }
                if (!silent) {
                    _snackbarMessage.value = when {
                        result.notModified -> "Already up to date"
                        result.fetchedBlobCount > 0 ->
                            "Synced ${result.fetchedBlobCount} new file${if (result.fetchedBlobCount == 1) "" else "s"}"
                        else -> "Sync complete"
                    }
                }
            } catch (e: Exception) {
                val msg = e.message?.ifBlank { e.javaClass.simpleName } ?: "Sync failed"
                _errorMessage.value = msg
                if (!silent) {
                    _snackbarMessage.value = "Sync failed: $msg"
                }
            } finally {
                _isSyncing.value = false
            }
        }
    }

    fun sendMessage(
        to: List<String>,
        subject: String,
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
        onSuccess: (MailMessage) -> Unit = {},
    ) {
        if (_isSending.value) return
        viewModelScope.launch {
            _isSending.value = true
            _errorMessage.value = null
            try {
                val sent = repository.sendMessage(
                    to = to,
                    subject = subject,
                    body = body,
                    type = type,
                    cc = cc,
                    planId = planId,
                    threadId = threadId,
                    replyTo = replyTo,
                    priority = priority,
                    expectsReply = expectsReply,
                    repo = repo,
                    branch = branch,
                )
                _snackbarMessage.value = "Sent ${sent.type} to ${sent.to.joinToString(", ")}"
                onSuccess(sent)
            } catch (e: Exception) {
                val msg = e.message?.ifBlank { e.javaClass.simpleName } ?: "Send failed"
                _errorMessage.value = msg
                _snackbarMessage.value = "Failed to send: $msg"
            } finally {
                _isSending.value = false
            }
        }
    }

    fun replyToMessage(
        parent: MailMessage,
        body: String,
        type: String = "note",
        to: List<String> = emptyList(),
        expectsReply: Boolean = false,
        priority: String = "normal",
        onSuccess: (MailMessage) -> Unit = {},
    ) {
        val resolvedTo = to.ifEmpty { inheritReplyRecipients(parent) }
        sendMessage(
            to = resolvedTo,
            subject = "",
            body = body,
            type = type,
            planId = parent.planId,
            threadId = parent.threadId.ifBlank { parent.id },
            replyTo = parent.id,
            priority = priority,
            expectsReply = expectsReply,
            repo = parent.repo,
            branch = parent.branch,
            onSuccess = onSuccess,
        )
    }

    fun markRead(msgIds: Collection<String>, silent: Boolean = true) {
        val cleanIds = msgIds.map { it.trim() }.filter { it.isNotEmpty() }.distinct()
        if (cleanIds.isEmpty() || !settings.value.isConfigured) return
        viewModelScope.launch {
            try {
                repository.markMessages(msgIds = cleanIds, read = true, ack = false, archive = false)
                if (!silent) {
                    _snackbarMessage.value = "Marked as read"
                }
            } catch (e: Exception) {
                if (!silent) {
                    _snackbarMessage.value = "Failed to mark read: ${e.message ?: "unknown error"}"
                }
            }
        }
    }

    fun markThreadReadIfNeeded(threadMessages: List<MailMessage>) {
        val unreadIds = threadMessages
            .filter { it.isAddressedToMe && !it.isRead }
            .map { it.id }
        if (unreadIds.isNotEmpty()) {
            markRead(unreadIds, silent = true)
        }
    }

    fun markAck(msgIds: Collection<String>, onSuccess: () -> Unit = {}) {
        val cleanIds = msgIds.map { it.trim() }.filter { it.isNotEmpty() }.distinct()
        if (cleanIds.isEmpty()) return
        viewModelScope.launch {
            _isSending.value = true
            try {
                repository.markMessages(msgIds = cleanIds, read = true, ack = true, archive = false)
                _snackbarMessage.value = if (cleanIds.size == 1) "Message acknowledged" else "Thread acknowledged"
                onSuccess()
            } catch (e: Exception) {
                _snackbarMessage.value = "Ack failed: ${e.message ?: "unknown error"}"
            } finally {
                _isSending.value = false
            }
        }
    }

    fun markArchive(msgIds: Collection<String>, onSuccess: () -> Unit = {}) {
        val cleanIds = msgIds.map { it.trim() }.filter { it.isNotEmpty() }.distinct()
        if (cleanIds.isEmpty()) return
        viewModelScope.launch {
            _isSending.value = true
            try {
                repository.markMessages(msgIds = cleanIds, read = true, ack = false, archive = true)
                _snackbarMessage.value = if (cleanIds.size == 1) "Message archived" else "Thread archived"
                onSuccess()
            } catch (e: Exception) {
                _snackbarMessage.value = "Archive failed: ${e.message ?: "unknown error"}"
            } finally {
                _isSending.value = false
            }
        }
    }

    fun createPlan(
        title: String,
        planId: String? = null,
        body: String = "",
        repo: String = "",
        branch: String = "",
        participants: List<String> = emptyList(),
        status: String = "active",
        onSuccess: (CodingPlan) -> Unit = {},
    ) {
        if (_isSending.value) return
        viewModelScope.launch {
            _isSending.value = true
            try {
                val plan = repository.createPlan(
                    title = title,
                    planId = planId,
                    body = body,
                    repo = repo,
                    branch = branch,
                    participants = participants,
                    status = status,
                )
                _snackbarMessage.value = "Created plan ${plan.id}"
                onSuccess(plan)
            } catch (e: Exception) {
                _snackbarMessage.value = "Failed to create plan: ${e.message ?: "unknown error"}"
            } finally {
                _isSending.value = false
            }
        }
    }

    fun postPlanUpdate(
        planId: String,
        note: String = "",
        status: String? = null,
        addParticipants: List<String> = emptyList(),
        onSuccess: () -> Unit = {},
    ) {
        if (_isSending.value) return
        viewModelScope.launch {
            _isSending.value = true
            try {
                repository.postPlanUpdate(
                    planId = planId,
                    note = note,
                    status = status,
                    addParticipants = addParticipants,
                )
                _snackbarMessage.value = "Posted update to $planId"
                onSuccess()
            } catch (e: Exception) {
                _snackbarMessage.value = "Update failed: ${e.message ?: "unknown error"}"
            } finally {
                _isSending.value = false
            }
        }
    }

    fun registerPresence(
        role: String = "human",
        capabilities: List<String> = listOf("review", "decisions", "mobile"),
        note: String = "Android mobile client",
        onSuccess: () -> Unit = {},
    ) {
        if (_isSending.value) return
        viewModelScope.launch {
            _isSending.value = true
            try {
                val peer = repository.registerPresence(
                    role = role,
                    capabilities = capabilities,
                    note = note,
                )
                _snackbarMessage.value = "Registered ${peer.agentId}@${peer.node}"
                onSuccess()
            } catch (e: Exception) {
                _snackbarMessage.value = "Registration failed: ${e.message ?: "unknown error"}"
            } finally {
                _isSending.value = false
            }
        }
    }

    fun releaseClaim(claim: FileClaim, onSuccess: () -> Unit = {}) {
        if (_isSending.value) return
        viewModelScope.launch {
            _isSending.value = true
            try {
                repository.releaseClaim(claim)
                _snackbarMessage.value = "Released claim ${claim.id.take(8)}"
                onSuccess()
            } catch (e: Exception) {
                _snackbarMessage.value = "Release failed: ${e.message ?: "unknown error"}"
            } finally {
                _isSending.value = false
            }
        }
    }

    fun testConnection(candidate: AppSettings) {
        if (_isTestingConnection.value) return
        viewModelScope.launch {
            _isTestingConnection.value = true
            _connectionTestResult.value = null
            try {
                val info = repository.testConnection(candidate)
                _connectionTestResult.value = ConnectionTestResult.Success(info)
            } catch (e: Exception) {
                _connectionTestResult.value = ConnectionTestResult.Failure(
                    e.message?.ifBlank { e.javaClass.simpleName } ?: "Connection failed",
                )
            } finally {
                _isTestingConnection.value = false
            }
        }
    }

    fun saveSettings(candidate: AppSettings, showToast: Boolean = true) {
        val prev = settingsStore.getSettings()
        val repoChanged = prev.owner != candidate.owner.trim() ||
            prev.repo != candidate.repo.trim() ||
            prev.branch != candidate.branch.trim().ifBlank { AppSettings.DEFAULT_BRANCH } ||
            prev.apiBaseUrl != candidate.apiBaseUrl.trim().trimEnd('/').ifBlank { AppSettings.DEFAULT_API_BASE_URL }

        settingsStore.saveSettings(candidate)
        if (repoChanged) {
            repository.clearLocalCache()
        }
        app.applySyncSchedule()
        if (showToast) {
            _snackbarMessage.value = "Settings saved"
        }
    }

    fun saveSettingsAndTest(candidate: AppSettings) {
        if (_isTestingConnection.value || _isSyncing.value) return
        viewModelScope.launch {
            _isTestingConnection.value = true
            _connectionTestResult.value = null
            try {
                val info = repository.testConnection(candidate)
                _connectionTestResult.value = ConnectionTestResult.Success(info)
                val normalized = candidate.copy(
                    branch = candidate.branch.trim().ifBlank { info.defaultBranch },
                )
                saveSettings(normalized, showToast = false)
                _snackbarMessage.value = "Connected to ${info.fullName}. Syncing..."
                syncNow(forceFullRebuild = true, silent = false)
            } catch (e: Exception) {
                val msg = e.message?.ifBlank { e.javaClass.simpleName } ?: "Connection test failed"
                _connectionTestResult.value = ConnectionTestResult.Failure(msg)
                _snackbarMessage.value = "Connection failed: $msg"
            } finally {
                _isTestingConnection.value = false
            }
        }
    }

    fun updateSyncPreferences(notificationsEnabled: Boolean, syncIntervalMinutes: Int) {
        settingsStore.updateSettings { current ->
            current.copy(
                notificationsEnabled = notificationsEnabled,
                syncIntervalMinutes = syncIntervalMinutes,
            )
        }
        app.applySyncSchedule()
    }

    fun clearCache() {
        repository.clearLocalCache()
        _snackbarMessage.value = "Local cache cleared"
    }
}
