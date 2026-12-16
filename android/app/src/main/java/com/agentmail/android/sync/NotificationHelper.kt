package com.agentmail.android.sync

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.agentmail.android.R
import com.agentmail.android.data.MailMessage

/**
 * Manages the `agent_mail_alerts` notification channel and renders crisp Android notifications
 * for newly arrived unread actionable mails. Tapping a notification opens `MainActivity` with
 * [EXTRA_THREAD_ID].
 */
object NotificationHelper {

    const val CHANNEL_ID = "agent_mail_alerts"
    const val EXTRA_THREAD_ID = "extra_thread_id"
    const val EXTRA_MESSAGE_ID = "extra_message_id"

    private const val MAIN_ACTIVITY_CLASS = "com.agentmail.android.MainActivity"
    private const val GROUP_KEY_MAIL = "com.agentmail.android.GROUP_NEW_MAIL"
    private const val SUMMARY_NOTIFICATION_ID = 10_000
    private const val MAX_INDIVIDUAL_NOTIFICATIONS = 5

    /** Ensures the `agent_mail_alerts` notification channel exists (safe to call repeatedly). */
    fun ensureChannel(context: Context) {
        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            context.getString(R.string.notification_channel_name),
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = context.getString(R.string.notification_channel_description)
            enableVibration(true)
        }
        manager.createNotificationChannel(channel)
    }

    /** Returns true if the app currently holds permission to post Android notifications. */
    fun hasNotificationPermission(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return true
        return ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.POST_NOTIFICATIONS,
        ) == PackageManager.PERMISSION_GRANTED
    }

    /**
     * Posts Android notifications for newly arrived unread actionable [messages].
     *
     * On initial sync with more than 3 unread items, posts a single digest notification instead
     * of flooding the shade.
     */
    fun notifyNewMessages(
        context: Context,
        messages: List<MailMessage>,
        isInitialSync: Boolean = false,
    ) {
        if (messages.isEmpty() || !hasNotificationPermission(context)) return
        ensureChannel(context)

        val nm = NotificationManagerCompat.from(context)

        if (isInitialSync && messages.size > 3) {
            postDigestNotification(context, nm, messages)
            return
        }

        val toShow = messages.take(MAX_INDIVIDUAL_NOTIFICATIONS)
        for (msg in toShow) {
            val title = buildTitle(msg)
            val preview = msg.bodyPreview(160).ifBlank { msg.subject }
            val subText = buildSubText(msg)
            val priority = when {
                msg.type == "blocker" || msg.priority == "urgent" -> NotificationCompat.PRIORITY_HIGH
                msg.priority == "high" -> NotificationCompat.PRIORITY_HIGH
                else -> NotificationCompat.PRIORITY_DEFAULT
            }

            val notification = NotificationCompat.Builder(context, CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_notification_mail)
                .setContentTitle(title)
                .setContentText(preview)
                .setSubText(subText)
                .setStyle(NotificationCompat.BigTextStyle().bigText(preview))
                .setPriority(priority)
                .setCategory(NotificationCompat.CATEGORY_MESSAGE)
                .setAutoCancel(true)
                .setGroup(GROUP_KEY_MAIL)
                .setContentIntent(createThreadPendingIntent(context, msg))
                .build()

            safeNotify(nm, notificationIdFor(msg.id), notification)
        }

        if (messages.size > 1) {
            postDigestNotification(context, nm, messages, asGroupSummary = true)
        }
    }

    private fun postDigestNotification(
        context: Context,
        nm: NotificationManagerCompat,
        messages: List<MailMessage>,
        asGroupSummary: Boolean = false,
    ) {
        val inboxStyle = NotificationCompat.InboxStyle()
            .setBigContentTitle("${messages.size} actionable agent messages")
        messages.take(5).forEach { msg ->
            inboxStyle.addLine("${msg.from} [${msg.type}]: ${msg.subject}")
        }
        if (messages.size > 5) {
            inboxStyle.setSummaryText("+${messages.size - 5} more")
        }

        val firstThread = messages.firstOrNull()
        val intent = Intent().apply {
            setClassName(context.packageName, MAIN_ACTIVITY_CLASS)
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            if (messages.size == 1 && firstThread != null) {
                putExtra(EXTRA_THREAD_ID, firstThread.threadId.ifBlank { firstThread.id })
                putExtra(EXTRA_MESSAGE_ID, firstThread.id)
            }
        }
        val pendingIntent = PendingIntent.getActivity(
            context,
            SUMMARY_NOTIFICATION_ID,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val builder = NotificationCompat.Builder(context, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_notification_mail)
            .setContentTitle("Agent Mail (${messages.size})")
            .setContentText("${messages.size} unread actionable messages waiting")
            .setStyle(inboxStyle)
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)

        if (asGroupSummary) {
            builder.setGroup(GROUP_KEY_MAIL).setGroupSummary(true)
        }

        safeNotify(nm, SUMMARY_NOTIFICATION_ID, builder.build())
    }

    private fun createThreadPendingIntent(context: Context, msg: MailMessage): PendingIntent {
        val threadId = msg.threadId.ifBlank { msg.id }
        val intent = Intent().apply {
            setClassName(context.packageName, MAIN_ACTIVITY_CLASS)
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_THREAD_ID, threadId)
            putExtra(EXTRA_MESSAGE_ID, msg.id)
        }
        return PendingIntent.getActivity(
            context,
            notificationIdFor(msg.id),
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    private fun buildTitle(msg: MailMessage): String {
        val urgentPrefix = if (msg.priority == "urgent" || msg.type == "blocker") "⚠ " else ""
        return "$urgentPrefix${msg.from}: ${msg.subject}"
    }

    private fun buildSubText(msg: MailMessage): String = buildString {
        append(msg.type)
        if (!msg.planId.isNullOrBlank()) {
            append(" · ")
            append(msg.planId)
        }
    }

    private fun notificationIdFor(msgId: String): Int =
        (msgId.hashCode() and 0x7FFFFFFF).coerceAtLeast(100)

    private fun safeNotify(
        nm: NotificationManagerCompat,
        id: Int,
        notification: android.app.Notification,
    ) {
        try {
            nm.notify(id, notification)
        } catch (_: SecurityException) {
            // Permission may have been revoked between check and notify call
        }
    }
}
