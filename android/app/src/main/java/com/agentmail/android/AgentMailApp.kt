package com.agentmail.android

import android.app.Application
import com.agentmail.android.data.GitHubApiClient
import com.agentmail.android.data.LocalCache
import com.agentmail.android.data.MailRepository
import com.agentmail.android.data.SettingsStore
import com.agentmail.android.ota.OtaBundleManager
import com.agentmail.android.sync.NotificationHelper
import com.agentmail.android.sync.SyncScheduler

/**
 * Application entrypoint holding process-wide singletons for settings, local cache, GitHub client,
 * [MailRepository], and [OtaBundleManager]. Also ensures the Android notification channel and
 * periodic sync schedule are initialized on startup.
 */
class AgentMailApp : Application() {

    val external by lazy { com.agentmail.android.data.ExternalBoxes(this) }

    lateinit var settingsStore: SettingsStore
        private set

    lateinit var localCache: LocalCache
        private set

    lateinit var apiClient: GitHubApiClient
        private set

    lateinit var repository: MailRepository
        private set

    lateinit var otaBundleManager: OtaBundleManager
        private set

    override fun onCreate() {
        super.onCreate()
        settingsStore = SettingsStore(this)
        localCache = LocalCache(this)
        apiClient = GitHubApiClient()
        repository = MailRepository(
            settingsStore = settingsStore,
            localCache = localCache,
            apiClient = apiClient,
        )
        otaBundleManager = OtaBundleManager(this)

        NotificationHelper.ensureChannel(this)
        applySyncSchedule()
    }

    /**
     * Synchronizes WorkManager's periodic sync schedule with the current [SettingsStore] state.
     */
    fun applySyncSchedule() {
        val settings = settingsStore.getSettings()
        if (settings.isConfigured && settings.notificationsEnabled) {
            SyncScheduler.schedulePeriodicSync(this, settings.syncIntervalMinutes)
        } else {
            SyncScheduler.cancelSync(this)
        }
    }
}
