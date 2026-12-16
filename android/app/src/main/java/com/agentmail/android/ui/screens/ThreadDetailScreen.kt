package com.agentmail.android.ui.screens

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Archive
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.filled.Code
import androidx.compose.material.icons.filled.ExpandLess
import androidx.compose.material.icons.filled.ExpandMore
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.outlined.Description
import androidx.compose.material.icons.outlined.DoneAll
import androidx.compose.material.icons.outlined.Edit
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.AssistChip
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.agentmail.android.data.MailMessage
import com.agentmail.android.ui.MailViewModel
import com.agentmail.android.ui.components.AgentChip
import com.agentmail.android.ui.components.MarkdownView
import com.agentmail.android.ui.components.MsgTypeChip
import com.agentmail.android.ui.components.PriorityChip
import com.agentmail.android.ui.components.TagPill
import com.agentmail.android.ui.components.detailedTimeLabel
import com.agentmail.android.ui.components.relativeTimeLabel

private val QUICK_REPLY_TYPES = listOf(
    "decision",
    "review.result",
    "note",
    "question",
    "handoff",
    "blocker",
)

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun ThreadDetailScreen(
    threadId: String,
    viewModel: MailViewModel,
    onBack: () -> Unit,
    onOpenPlan: (String) -> Unit,
) {
    val snapshot by viewModel.snapshot.collectAsStateWithLifecycle()
    val isSyncing by viewModel.isSyncing.collectAsStateWithLifecycle()
    val isSending by viewModel.isSending.collectAsStateWithLifecycle()

    val messages = remember(snapshot, threadId) { snapshot.threadMessages(threadId) }
    val latestMessage = messages.lastOrNull()
    val rootMessage = messages.firstOrNull()
    val linkedPlanId = remember(messages) { messages.firstOrNull { !it.planId.isNullOrBlank() }?.planId }

    val unackedIds = remember(messages) {
        messages.filter { !it.isAcked }.map { it.id }
    }
    val allAcked = messages.isNotEmpty() && unackedIds.isEmpty()

    val unarchivedIds = remember(messages) {
        messages.filter { !it.isArchived }.map { it.id }
    }
    val allArchived = messages.isNotEmpty() && unarchivedIds.isEmpty()

    // Quick-reply state
    var replyBody by rememberSaveable(threadId) { mutableStateOf("") }
    var replyType by rememberSaveable(threadId) { mutableStateOf("note") }
    var expectsReply by rememberSaveable(threadId) { mutableStateOf(false) }
    var customRecipients by remember(threadId) { mutableStateOf<List<String>?>(null) }
    var showRecipientsDialog by remember { mutableStateOf(false) }

    val defaultRecipients = remember(latestMessage, snapshot.agentId) {
        latestMessage?.let { viewModel.inheritReplyRecipients(it) } ?: emptyList()
    }
    val effectiveRecipients = customRecipients ?: defaultRecipients

    val listState = rememberLazyListState()

    // Silently mark unread addressed-to-me messages in this thread as read
    LaunchedEffect(threadId, messages.size) {
        if (messages.isNotEmpty()) {
            viewModel.markThreadReadIfNeeded(messages)
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            imageVector = Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = "Back",
                        )
                    }
                },
                title = {
                    Column {
                        Text(
                            text = rootMessage?.subject?.ifBlank { "Thread" } ?: "Thread",
                            style = MaterialTheme.typography.titleMedium,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                        if (messages.isNotEmpty()) {
                            Text(
                                text = "${messages.size} message${if (messages.size == 1) "" else "s"}",
                                style = MaterialTheme.typography.labelSmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                    }
                },
                actions = {
                    if (messages.isNotEmpty()) {
                        IconButton(
                            onClick = { viewModel.markAck(unackedIds) },
                            enabled = !allAcked && !isSending,
                        ) {
                            Icon(
                                imageVector = if (allAcked) Icons.Filled.CheckCircle else Icons.Outlined.DoneAll,
                                contentDescription = if (allAcked) "Thread already acknowledged" else "Acknowledge thread",
                                tint = if (allAcked) {
                                    MaterialTheme.colorScheme.primary
                                } else {
                                    MaterialTheme.colorScheme.onSurfaceVariant
                                },
                            )
                        }
                        IconButton(
                            onClick = { viewModel.markArchive(unarchivedIds) },
                            enabled = !allArchived && !isSending,
                        ) {
                            Icon(
                                imageVector = Icons.Filled.Archive,
                                contentDescription = if (allArchived) "Thread archived" else "Archive thread",
                                tint = if (allArchived) {
                                    MaterialTheme.colorScheme.outline
                                } else {
                                    MaterialTheme.colorScheme.onSurfaceVariant
                                },
                            )
                        }
                    }
                    IconButton(
                        onClick = { viewModel.syncNow() },
                        enabled = !isSyncing,
                    ) {
                        if (isSyncing) {
                            CircularProgressIndicator(
                                modifier = Modifier.size(18.dp),
                                strokeWidth = 2.dp,
                            )
                        } else {
                            Icon(
                                imageVector = Icons.Filled.Refresh,
                                contentDescription = "Sync",
                            )
                        }
                    }
                },
            )
        },
        bottomBar = {
            if (latestMessage != null) {
                QuickReplyDock(
                    replyType = replyType,
                    onReplyTypeChange = { replyType = it },
                    expectsReply = expectsReply,
                    onExpectsReplyChange = { expectsReply = it },
                    recipients = effectiveRecipients,
                    onEditRecipients = { showRecipientsDialog = true },
                    body = replyBody,
                    onBodyChange = { replyBody = it },
                    isSending = isSending,
                    onSend = {
                        val trimmed = replyBody.trim()
                        if (trimmed.isNotEmpty() && effectiveRecipients.isNotEmpty()) {
                            viewModel.replyToMessage(
                                parent = latestMessage,
                                body = trimmed,
                                type = replyType,
                                to = effectiveRecipients,
                                expectsReply = expectsReply,
                                onSuccess = {
                                    replyBody = ""
                                    expectsReply = false
                                },
                            )
                        }
                    },
                )
            }
        },
    ) { innerPadding ->
        if (messages.isEmpty()) {
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(innerPadding)
                    .padding(24.dp),
                contentAlignment = Alignment.Center,
            ) {
                Column(
                    horizontalAlignment = Alignment.CenterHorizontally,
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    Text(
                        text = "Thread not found in local snapshot",
                        style = MaterialTheme.typography.titleMedium,
                    )
                    Text(
                        text = "ID: $threadId",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    OutlinedButton(onClick = { viewModel.syncNow() }) {
                        Text("Sync from GitHub")
                    }
                }
            }
        } else {
            LazyColumn(
                state = listState,
                modifier = Modifier
                    .fillMaxSize()
                    .padding(innerPadding),
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 10.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                if (!linkedPlanId.isNullOrBlank()) {
                    item(key = "plan_banner") {
                        AssistChip(
                            onClick = { onOpenPlan(linkedPlanId) },
                            leadingIcon = {
                                Icon(
                                    imageVector = Icons.Outlined.Description,
                                    contentDescription = null,
                                    modifier = Modifier.size(16.dp),
                                )
                            },
                            label = {
                                Text("Linked Plan: $linkedPlanId")
                            },
                        )
                    }
                }

                items(items = messages, key = { it.id }) { msg ->
                    ThreadMessageCard(
                        message = msg,
                        isSending = isSending,
                        onAckMessage = { viewModel.markAck(listOf(msg.id)) },
                    )
                }
            }
        }
    }

    if (showRecipientsDialog) {
        RecipientsPickerDialog(
            currentRecipients = effectiveRecipients,
            suggestions = viewModel.recipientSuggestions(),
            onDismiss = { showRecipientsDialog = false },
            onConfirm = { picked ->
                customRecipients = picked
                showRecipientsDialog = false
            },
        )
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun ThreadMessageCard(
    message: MailMessage,
    isSending: Boolean,
    onAckMessage: () -> Unit,
) {
    val darkTheme = isSystemInDarkTheme()
    val hasCodeContext = message.repo.isNotBlank() ||
        message.branch.isNotBlank() ||
        message.commit.isNotBlank() ||
        message.touchedFiles.isNotEmpty() ||
        message.refs.isNotEmpty()
    var codeContextExpanded by rememberSaveable(message.id) { mutableStateOf(false) }

    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(14.dp),
        colors = CardDefaults.cardColors(
            containerColor = MaterialTheme.colorScheme.surface,
        ),
        elevation = CardDefaults.cardElevation(defaultElevation = 1.dp),
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(14.dp),
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            // Sender + timestamp
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                AgentChip(
                    agentId = message.from,
                    node = message.node,
                )
                Text(
                    text = detailedTimeLabel(message.createdAt).ifBlank {
                        relativeTimeLabel(message.createdAt)
                    },
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }

            // To / Cc + badges
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Text(
                    text = buildString {
                        append("To: ${message.to.joinToString(", ")}")
                        if (message.cc.isNotEmpty()) {
                            append("  ·  Cc: ${message.cc.joinToString(", ")}")
                        }
                    },
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )

                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    MsgTypeChip(msgType = message.type)
                    if (message.priority != "normal") {
                        PriorityChip(priority = message.priority)
                    }
                    if (message.expectsReply) {
                        TagPill(
                            text = "Expects reply",
                            containerColor = if (darkTheme) Color(0xFF78350F) else Color(0xFFFEF3C7),
                            contentColor = if (darkTheme) Color(0xFFFDE68A) else Color(0xFF92400E),
                        )
                    }
                    if (message.isArchived) {
                        TagPill(
                            text = "Archived",
                            containerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
                            contentColor = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                }
            }

            // Collapsible code context card
            if (hasCodeContext) {
                Surface(
                    color = MaterialTheme.colorScheme.surfaceContainerLow,
                    shape = RoundedCornerShape(10.dp),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(modifier = Modifier.fillMaxWidth()) {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable { codeContextExpanded = !codeContextExpanded }
                                .padding(horizontal = 10.dp, vertical = 8.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Icon(
                                imageVector = Icons.Filled.Code,
                                contentDescription = null,
                                modifier = Modifier.size(16.dp),
                                tint = MaterialTheme.colorScheme.primary,
                            )
                            Text(
                                text = buildString {
                                    append("Code Context")
                                    if (message.branch.isNotBlank()) append(" · ${message.branch}")
                                    if (message.touchedFiles.isNotEmpty()) {
                                        append(" (${message.touchedFiles.size} file${if (message.touchedFiles.size == 1) "" else "s"})")
                                    }
                                },
                                style = MaterialTheme.typography.labelMedium,
                                color = MaterialTheme.colorScheme.onSurface,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                                modifier = Modifier.weight(1f),
                            )
                            Icon(
                                imageVector = if (codeContextExpanded) {
                                    Icons.Filled.ExpandLess
                                } else {
                                    Icons.Filled.ExpandMore
                                },
                                contentDescription = if (codeContextExpanded) "Collapse" else "Expand",
                                modifier = Modifier.size(18.dp),
                                tint = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }

                        AnimatedVisibility(visible = codeContextExpanded) {
                            Column(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .padding(start = 10.dp, end = 10.dp, bottom = 10.dp),
                                verticalArrangement = Arrangement.spacedBy(4.dp),
                            ) {
                                HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
                                Spacer(modifier = Modifier.height(2.dp))
                                if (message.repo.isNotBlank()) {
                                    ContextDetailRow(label = "Repo", value = message.repo)
                                }
                                if (message.branch.isNotBlank()) {
                                    ContextDetailRow(label = "Branch", value = message.branch)
                                }
                                if (message.commit.isNotBlank()) {
                                    ContextDetailRow(label = "Commit", value = message.commit.take(12))
                                }
                                if (message.touchedFiles.isNotEmpty()) {
                                    Text(
                                        text = "Touched files:",
                                        style = MaterialTheme.typography.labelSmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    )
                                    message.touchedFiles.forEach { file ->
                                        Text(
                                            text = "• $file",
                                            style = MaterialTheme.typography.bodySmall.copy(
                                                fontFamily = FontFamily.Monospace,
                                            ),
                                            color = MaterialTheme.colorScheme.onSurface,
                                        )
                                    }
                                }
                                if (message.refs.isNotEmpty()) {
                                    Text(
                                        text = "Refs:",
                                        style = MaterialTheme.typography.labelSmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    )
                                    message.refs.forEach { ref ->
                                        Text(
                                            text = "• $ref",
                                            style = MaterialTheme.typography.bodySmall,
                                            color = MaterialTheme.colorScheme.primary,
                                        )
                                    }
                                }
                            }
                        }
                    }
                }
            }

            // Message Markdown body
            if (message.body.isNotBlank()) {
                MarkdownView(
                    markdown = message.body,
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            // Footer: ID + monotonic Ack button
            HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.6f))
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Text(
                    text = message.id.take(10),
                    style = MaterialTheme.typography.labelSmall.copy(fontFamily = FontFamily.Monospace),
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )

                if (message.isAcked) {
                    TagPill(
                        text = "✓ Acked",
                        containerColor = if (darkTheme) Color(0xFF064E3B) else Color(0xFFD1FAE5),
                        contentColor = if (darkTheme) Color(0xFFA7F3D0) else Color(0xFF065F46),
                    )
                } else {
                    TextButton(
                        onClick = onAckMessage,
                        enabled = !isSending,
                        contentPadding = PaddingValues(horizontal = 10.dp, vertical = 2.dp),
                    ) {
                        Icon(
                            imageVector = Icons.Filled.Check,
                            contentDescription = null,
                            modifier = Modifier.size(16.dp),
                        )
                        Spacer(modifier = Modifier.width(4.dp))
                        Text("Ack")
                    }
                }
            }
        }
    }
}

@Composable
private fun ContextDetailRow(label: String, value: String) {
    Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(
            text = "$label:",
            style = MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        Text(
            text = value,
            style = MaterialTheme.typography.bodySmall.copy(fontFamily = FontFamily.Monospace),
            color = MaterialTheme.colorScheme.onSurface,
        )
    }
}

@Composable
private fun QuickReplyDock(
    replyType: String,
    onReplyTypeChange: (String) -> Unit,
    expectsReply: Boolean,
    onExpectsReplyChange: (Boolean) -> Unit,
    recipients: List<String>,
    onEditRecipients: () -> Unit,
    body: String,
    onBodyChange: (String) -> Unit,
    isSending: Boolean,
    onSend: () -> Unit,
) {
    Surface(
        tonalElevation = 4.dp,
        shadowElevation = 6.dp,
        color = MaterialTheme.colorScheme.surface,
        modifier = Modifier
            .fillMaxWidth()
            .imePadding()
            .navigationBarsPadding(),
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 12.dp, vertical = 8.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            // Scrollable quick type chips
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                QUICK_REPLY_TYPES.forEach { type ->
                    FilterChip(
                        selected = replyType == type,
                        onClick = { onReplyTypeChange(type) },
                        label = {
                            Text(
                                text = type,
                                style = MaterialTheme.typography.labelSmall,
                            )
                        },
                    )
                }
            }

            // Recipients chip + expectsReply toggle
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                AssistChip(
                    onClick = onEditRecipients,
                    modifier = Modifier.weight(1f),
                    leadingIcon = {
                        Icon(
                            imageVector = Icons.Outlined.Edit,
                            contentDescription = "Edit recipients",
                            modifier = Modifier.size(14.dp),
                        )
                    },
                    label = {
                        Text(
                            text = if (recipients.isEmpty()) {
                                "To: (tap to pick)"
                            } else {
                                "To: ${recipients.joinToString(", ")}"
                            },
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            style = MaterialTheme.typography.labelSmall,
                        )
                    },
                )
                FilterChip(
                    selected = expectsReply,
                    onClick = { onExpectsReplyChange(!expectsReply) },
                    label = {
                        Text(
                            text = "Expects reply",
                            style = MaterialTheme.typography.labelSmall,
                        )
                    },
                )
            }

            // Input + Send button
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.Bottom,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                OutlinedTextField(
                    value = body,
                    onValueChange = onBodyChange,
                    modifier = Modifier.weight(1f),
                    placeholder = { Text("Quick reply (Markdown supported)...") },
                    minLines = 1,
                    maxLines = 5,
                    shape = RoundedCornerShape(14.dp),
                    textStyle = MaterialTheme.typography.bodyMedium,
                )
                FilledIconButton(
                    onClick = onSend,
                    enabled = !isSending && body.isNotBlank() && recipients.isNotEmpty(),
                    modifier = Modifier.size(48.dp),
                ) {
                    if (isSending) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(20.dp),
                            strokeWidth = 2.dp,
                            color = MaterialTheme.colorScheme.onPrimary,
                        )
                    } else {
                        Icon(
                            imageVector = Icons.AutoMirrored.Filled.Send,
                            contentDescription = "Send reply",
                        )
                    }
                }
            }
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun RecipientsPickerDialog(
    currentRecipients: List<String>,
    suggestions: List<String>,
    onDismiss: () -> Unit,
    onConfirm: (List<String>) -> Unit,
) {
    var selected by remember { mutableStateOf(currentRecipients.distinct()) }
    var customInput by remember { mutableStateOf("") }
    val allChoices = remember(suggestions, selected) {
        (suggestions + selected).distinct()
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Reply Recipients") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    allChoices.forEach { recipient ->
                        val isPicked = recipient in selected
                        FilterChip(
                            selected = isPicked,
                            onClick = {
                                selected = if (isPicked) {
                                    selected.filterNot { it == recipient }
                                } else {
                                    selected + recipient
                                }
                            },
                            label = { Text(recipient) },
                        )
                    }
                }

                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    OutlinedTextField(
                        value = customInput,
                        onValueChange = { customInput = it },
                        modifier = Modifier.weight(1f),
                        placeholder = { Text("Add agent or @plan:id") },
                        singleLine = true,
                    )
                    IconButton(
                        onClick = {
                            val clean = customInput.trim()
                            if (clean.isNotEmpty() && clean !in selected) {
                                selected = selected + clean
                                customInput = ""
                            }
                        },
                    ) {
                        Icon(Icons.Filled.Add, contentDescription = "Add recipient")
                    }
                }
            }
        },
        confirmButton = {
            TextButton(
                onClick = { onConfirm(selected) },
                enabled = selected.isNotEmpty(),
            ) {
                Text("Done")
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text("Cancel")
            }
        },
    )
}
