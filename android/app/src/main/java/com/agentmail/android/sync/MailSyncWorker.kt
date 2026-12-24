package com.agentmail.android.sync

import android.content.Context
import android.util.Log
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.agentmail.android.data.GitHubAuthException
import com.agentmail.android.data.LocalCache
import com.agentmail.android.data.MailRepository
import com.agentmail.android.data.SettingsStore
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * WorkManager background worker that incrementally syncs the configured Agent Mail GitHub
 * repository and triggers notifications for newly arrived unread actionable messages.
 */
class MailSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val settingsStore = SettingsStore(applicationContext)
        val settings = settingsStore.getSettings()
        if (!settings.isConfigured) {
            return Result.success()
        }

        val repository = MailRepository(
            settingsStore = settingsStore,
            localCache = LocalCache(applicationContext),
        )

        return try {
            val syncResult = repository.syncNow()
            if (settings.notificationsEnabled && syncResult.newActionableMessages.isNotEmpty()) {
                NotificationHelper.notifyNewMessages(
                    context = applicationContext,
                    messages = syncResult.newActionableMessages,
                    isInitialSync = syncResult.isInitialSync,
                )
                settingsStore.addNotifiedIds(syncResult.newActionableMessages.map { it.id })
            }
            Result.success()
        } catch (authError: GitHubAuthException) {
            Log.w(TAG, "Background sync authentication error: ${authError.message}")
            Result.failure()
        } catch (ioError: IOException) {
            Log.w(TAG, "Background sync transient error (attempt $runAttemptCount): ${ioError.message}")
            if (runAttemptCount < MAX_RETRY_ATTEMPTS) Result.retry() else Result.failure()
        } catch (unexpected: Exception) {
            Log.e(TAG, "Background sync failed unexpectedly", unexpected)
            Result.failure()
        }
    }

    companion object {
        private const val TAG = "MailSyncWorker"
        private const val MAX_RETRY_ATTEMPTS = 3
    }
}

/**
 * Schedules, triggers, and cancels WorkManager sync jobs for [MailSyncWorker].
 */
object SyncScheduler {

    const val PERIODIC_WORK_NAME = "agent_mail_periodic_sync"
    const val IMMEDIATE_WORK_NAME = "agent_mail_immediate_sync"
    private const val MIN_INTERVAL_MINUTES = 15L

    /**
     * Enqueues or updates the periodic background sync job with a minimum interval of 15 minutes.
     */
    fun schedulePeriodicSync(context: Context, intervalMinutes: Int) {
        val clampedMinutes = intervalMinutes.toLong().coerceAtLeast(MIN_INTERVAL_MINUTES)
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        val request = PeriodicWorkRequestBuilder<MailSyncWorker>(
            repeatInterval = clampedMinutes,
            repeatIntervalTimeUnit = TimeUnit.MINUTES,
        )
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 1, TimeUnit.MINUTES)
            .build()

        WorkManager.getInstance(context.applicationContext).enqueueUniquePeriodicWork(
            PERIODIC_WORK_NAME,
            ExistingPeriodicWorkPolicy.UPDATE,
            request,
        )
    }

    /**
     * Enqueues a one-shot immediate sync when network connectivity is available.
     */
    fun triggerImmediateSync(context: Context) {
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        val request = OneTimeWorkRequestBuilder<MailSyncWorker>()
            .setConstraints(constraints)
            .build()

        WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
            IMMEDIATE_WORK_NAME,
            ExistingWorkPolicy.KEEP,
            request,
        )
    }

    /**
     * Cancels the periodic background sync job.
     */
    fun cancelSync(context: Context) {
        WorkManager.getInstance(context.applicationContext).cancelUniqueWork(PERIODIC_WORK_NAME)
    }
}

/** Explicit opt-in per external store, independent of the internal notification preference. */
class ExternalSyncWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result {
        val app = applicationContext as com.agentmail.android.AgentMailApp
        return if (app.external.backgroundSync()) Result.success()
            else if (runAttemptCount < 3) Result.retry() else Result.failure()
    }

    companion object {
        fun schedule(context: Context) {
            val task = PeriodicWorkRequestBuilder<ExternalSyncWorker>(15, TimeUnit.MINUTES)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(
                "agent_mail_external_sync", ExistingPeriodicWorkPolicy.KEEP, task)
        }
    }
}
