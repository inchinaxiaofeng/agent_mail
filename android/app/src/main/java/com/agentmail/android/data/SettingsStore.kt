package com.agentmail.android.data

import android.content.Context
import android.content.SharedPreferences
import android.util.Log
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import java.util.concurrent.ConcurrentHashMap
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * Persists [AppSettings] including GitHub credentials, agent identity, sync cursors, and
 * notification deduplication state.
 *
 * Uses [EncryptedSharedPreferences] on Android with a graceful fallback to `MODE_PRIVATE`
 * [SharedPreferences] so KeyStore quirks on certain Android ROMs never crash the app.
 */
class SettingsStore private constructor(
    private val backend: KeyValueBackend,
) {
    private val _settingsFlow = MutableStateFlow(readFromBackend())

    /** Reactive stream of the current [AppSettings]. */
    val settingsFlow: StateFlow<AppSettings> = _settingsFlow.asStateFlow()

    /** Production Android constructor backed by EncryptedSharedPreferences (with safe fallback). */
    constructor(context: Context) : this(SharedPrefsBackend(createSharedPreferences(context)))

    fun getSettings(): AppSettings = _settingsFlow.value

    /**
     * Persists [settings]. Automatically clears `lastTreeSha` and `lastTreeEtag` if the target
     * repository (`owner`, `repo`, `branch`, or `apiBaseUrl`) changed.
     */
    fun saveSettings(settings: AppSettings) {
        val previous = _settingsFlow.value
        val repoChanged = previous.owner != settings.owner ||
            previous.repo != settings.repo ||
            previous.branch != settings.branch ||
            previous.apiBaseUrl != settings.apiBaseUrl

        val sanitized = settings.copy(
            owner = settings.owner.trim(),
            repo = settings.repo.trim(),
            branch = settings.branch.trim().ifBlank { AppSettings.DEFAULT_BRANCH },
            token = settings.token.trim(),
            apiBaseUrl = settings.apiBaseUrl.trim().trimEnd('/').ifBlank { AppSettings.DEFAULT_API_BASE_URL },
            agentId = settings.agentId.trim().ifBlank { AppSettings.DEFAULT_AGENT_ID },
            nodeName = UlidGenerator.sanitizeToken(
                settings.nodeName,
                fallback = AppSettings.DEFAULT_NODE_NAME,
            ),
            syncIntervalMinutes = settings.syncIntervalMinutes.coerceAtLeast(15),
            lastTreeSha = if (repoChanged) "" else settings.lastTreeSha,
            lastTreeEtag = if (repoChanged) "" else settings.lastTreeEtag,
            lastSyncAt = if (repoChanged) "" else settings.lastSyncAt,
            otaOwner = settings.otaOwner.trim().ifBlank { AppSettings.DEFAULT_OTA_OWNER },
            otaRepo = settings.otaRepo.trim().ifBlank { AppSettings.DEFAULT_OTA_REPO },
            otaBranch = settings.otaBranch.trim().ifBlank { AppSettings.DEFAULT_OTA_BRANCH },
            otaPathPrefix = settings.otaPathPrefix.trim().trim('/').ifBlank { AppSettings.DEFAULT_OTA_PATH_PREFIX },
            otaAutoCheck = settings.otaAutoCheck,
        )

        writeToBackend(sanitized)
        _settingsFlow.value = sanitized
    }

    fun updateSettings(transform: (AppSettings) -> AppSettings): AppSettings {
        val updated = transform(_settingsFlow.value)
        saveSettings(updated)
        return _settingsFlow.value
    }

    fun updateSyncState(lastSyncAt: String, lastTreeSha: String, lastTreeEtag: String) {
        val current = _settingsFlow.value
        val updated = current.copy(
            lastSyncAt = lastSyncAt,
            lastTreeSha = lastTreeSha,
            lastTreeEtag = lastTreeEtag,
        )
        writeToBackend(updated)
        _settingsFlow.value = updated
    }

    fun clearSyncState() {
        updateSyncState(lastSyncAt = "", lastTreeSha = "", lastTreeEtag = "")
    }

    /**
     * Records [ids] as notified, retaining at most [maxRetained] newest ULIDs so storage stays bounded.
     */
    fun addNotifiedIds(ids: Collection<String>, maxRetained: Int = 500) {
        if (ids.isEmpty()) return
        val current = _settingsFlow.value
        val merged = (current.notifiedIds + ids)
            .filter { it.isNotBlank() }
            .sortedDescending()
            .take(maxRetained)
            .toSet()
        val updated = current.copy(notifiedIds = merged)
        writeToBackend(updated)
        _settingsFlow.value = updated
    }

    private fun readFromBackend(): AppSettings = AppSettings(
        owner = backend.getString(KEY_OWNER, ""),
        repo = backend.getString(KEY_REPO, ""),
        branch = backend.getString(KEY_BRANCH, AppSettings.DEFAULT_BRANCH)
            .ifBlank { AppSettings.DEFAULT_BRANCH },
        token = backend.getString(KEY_TOKEN, ""),
        apiBaseUrl = backend.getString(KEY_API_BASE_URL, AppSettings.DEFAULT_API_BASE_URL)
            .ifBlank { AppSettings.DEFAULT_API_BASE_URL },
        agentId = backend.getString(KEY_AGENT_ID, AppSettings.DEFAULT_AGENT_ID)
            .ifBlank { AppSettings.DEFAULT_AGENT_ID },
        nodeName = backend.getString(KEY_NODE_NAME, AppSettings.DEFAULT_NODE_NAME)
            .ifBlank { AppSettings.DEFAULT_NODE_NAME },
        syncIntervalMinutes = backend.getInt(
            KEY_SYNC_INTERVAL_MINUTES,
            AppSettings.DEFAULT_SYNC_INTERVAL_MINUTES,
        ).coerceAtLeast(15),
        notificationsEnabled = backend.getBoolean(KEY_NOTIFICATIONS_ENABLED, true),
        notifiedIds = backend.getStringSet(KEY_NOTIFIED_IDS),
        lastSyncAt = backend.getString(KEY_LAST_SYNC_AT, ""),
        lastTreeSha = backend.getString(KEY_LAST_TREE_SHA, ""),
        lastTreeEtag = backend.getString(KEY_LAST_TREE_ETAG, ""),
        otaOwner = backend.getString(KEY_OTA_OWNER, AppSettings.DEFAULT_OTA_OWNER)
            .ifBlank { AppSettings.DEFAULT_OTA_OWNER },
        otaRepo = backend.getString(KEY_OTA_REPO, AppSettings.DEFAULT_OTA_REPO)
            .ifBlank { AppSettings.DEFAULT_OTA_REPO },
        otaBranch = backend.getString(KEY_OTA_BRANCH, AppSettings.DEFAULT_OTA_BRANCH)
            .ifBlank { AppSettings.DEFAULT_OTA_BRANCH },
        otaPathPrefix = backend.getString(KEY_OTA_PATH_PREFIX, AppSettings.DEFAULT_OTA_PATH_PREFIX)
            .trim('/').ifBlank { AppSettings.DEFAULT_OTA_PATH_PREFIX },
        otaAutoCheck = backend.getBoolean(KEY_OTA_AUTO_CHECK, true),
    )

    private fun writeToBackend(settings: AppSettings) {
        backend.saveAll(
            strings = mapOf(
                KEY_OWNER to settings.owner,
                KEY_REPO to settings.repo,
                KEY_BRANCH to settings.branch,
                KEY_TOKEN to settings.token,
                KEY_API_BASE_URL to settings.apiBaseUrl,
                KEY_AGENT_ID to settings.agentId,
                KEY_NODE_NAME to settings.nodeName,
                KEY_LAST_SYNC_AT to settings.lastSyncAt,
                KEY_LAST_TREE_SHA to settings.lastTreeSha,
                KEY_LAST_TREE_ETAG to settings.lastTreeEtag,
                KEY_OTA_OWNER to settings.otaOwner,
                KEY_OTA_REPO to settings.otaRepo,
                KEY_OTA_BRANCH to settings.otaBranch,
                KEY_OTA_PATH_PREFIX to settings.otaPathPrefix,
            ),
            ints = mapOf(KEY_SYNC_INTERVAL_MINUTES to settings.syncIntervalMinutes),
            booleans = mapOf(
                KEY_NOTIFICATIONS_ENABLED to settings.notificationsEnabled,
                KEY_OTA_AUTO_CHECK to settings.otaAutoCheck,
            ),
            stringSets = mapOf(KEY_NOTIFIED_IDS to settings.notifiedIds),
        )
    }

    private interface KeyValueBackend {
        fun getString(key: String, default: String): String
        fun getInt(key: String, default: Int): Int
        fun getBoolean(key: String, default: Boolean): Boolean
        fun getStringSet(key: String): Set<String>
        fun saveAll(
            strings: Map<String, String>,
            ints: Map<String, Int>,
            booleans: Map<String, Boolean>,
            stringSets: Map<String, Set<String>>,
        )
    }

    private class SharedPrefsBackend(
        private val prefs: SharedPreferences,
    ) : KeyValueBackend {
        override fun getString(key: String, default: String): String =
            prefs.getString(key, default) ?: default

        override fun getInt(key: String, default: Int): Int =
            prefs.getInt(key, default)

        override fun getBoolean(key: String, default: Boolean): Boolean =
            prefs.getBoolean(key, default)

        override fun getStringSet(key: String): Set<String> =
            prefs.getStringSet(key, emptySet())?.toSet() ?: emptySet()

        override fun saveAll(
            strings: Map<String, String>,
            ints: Map<String, Int>,
            booleans: Map<String, Boolean>,
            stringSets: Map<String, Set<String>>,
        ) {
            prefs.edit().apply {
                strings.forEach { (k, v) -> putString(k, v) }
                ints.forEach { (k, v) -> putInt(k, v) }
                booleans.forEach { (k, v) -> putBoolean(k, v) }
                stringSets.forEach { (k, v) -> putStringSet(k, v.toSet()) }
            }.apply()
        }
    }

    private class InMemoryBackend : KeyValueBackend {
        private val data = ConcurrentHashMap<String, Any>()

        override fun getString(key: String, default: String): String =
            data[key] as? String ?: default

        override fun getInt(key: String, default: Int): Int =
            data[key] as? Int ?: default

        override fun getBoolean(key: String, default: Boolean): Boolean =
            data[key] as? Boolean ?: default

        @Suppress("UNCHECKED_CAST")
        override fun getStringSet(key: String): Set<String> =
            (data[key] as? Set<String>)?.toSet() ?: emptySet()

        override fun saveAll(
            strings: Map<String, String>,
            ints: Map<String, Int>,
            booleans: Map<String, Boolean>,
            stringSets: Map<String, Set<String>>,
        ) {
            strings.forEach { (k, v) -> data[k] = v }
            ints.forEach { (k, v) -> data[k] = v }
            booleans.forEach { (k, v) -> data[k] = v }
            stringSets.forEach { (k, v) -> data[k] = v.toSet() }
        }
    }

    companion object {
        private const val TAG = "SettingsStore"
        private const val ENCRYPTED_PREFS_NAME = "agent_mail_secure_prefs"
        private const val FALLBACK_PREFS_NAME = "agent_mail_prefs_fallback"

        private const val KEY_OWNER = "owner"
        private const val KEY_REPO = "repo"
        private const val KEY_BRANCH = "branch"
        private const val KEY_TOKEN = "token"
        private const val KEY_API_BASE_URL = "api_base_url"
        private const val KEY_AGENT_ID = "agent_id"
        private const val KEY_NODE_NAME = "node_name"
        private const val KEY_SYNC_INTERVAL_MINUTES = "sync_interval_minutes"
        private const val KEY_NOTIFICATIONS_ENABLED = "notifications_enabled"
        private const val KEY_NOTIFIED_IDS = "notified_ids"
        private const val KEY_LAST_SYNC_AT = "last_sync_at"
        private const val KEY_LAST_TREE_SHA = "last_tree_sha"
        private const val KEY_LAST_TREE_ETAG = "last_tree_etag"
        private const val KEY_OTA_OWNER = "ota_owner"
        private const val KEY_OTA_REPO = "ota_repo"
        private const val KEY_OTA_BRANCH = "ota_branch"
        private const val KEY_OTA_PATH_PREFIX = "ota_path_prefix"
        private const val KEY_OTA_AUTO_CHECK = "ota_auto_check"

        /** Creates an in-memory [SettingsStore] suitable for JVM unit tests. */
        fun inMemory(initial: AppSettings = AppSettings()): SettingsStore {
            val store = SettingsStore(InMemoryBackend())
            store.saveSettings(initial)
            return store
        }

        private fun createSharedPreferences(context: Context): SharedPreferences {
            val appContext = context.applicationContext
            return runCatching {
                val masterKey = MasterKey.Builder(appContext)
                    .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
                    .build()
                EncryptedSharedPreferences.create(
                    appContext,
                    ENCRYPTED_PREFS_NAME,
                    masterKey,
                    EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                    EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
                )
            }.getOrElse { error ->
                Log.w(
                    TAG,
                    "EncryptedSharedPreferences unavailable (${error.javaClass.simpleName}); " +
                        "falling back to MODE_PRIVATE SharedPreferences",
                    error,
                )
                appContext.getSharedPreferences(FALLBACK_PREFS_NAME, Context.MODE_PRIVATE)
            }
        }
    }
}
