package com.agentmail.android.ui.screens

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.ErrorOutline
import androidx.compose.material.icons.filled.Inbox
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.outlined.Forum
import androidx.compose.material.icons.outlined.MarkEmailRead
import androidx.compose.material.icons.outlined.VpnKey
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FloatingActionButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.InputChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.agentmail.android.data.MailMessage
import com.agentmail.android.data.MailViewFilter
import com.agentmail.android.ui.MailViewModel
import com.agentmail.android.ui.components.AgentChip
import com.agentmail.android.ui.components.MsgTypeChip
import com.agentmail.android.ui.components.PriorityChip
import com.agentmail.android.ui.components.TagPill
import com.agentmail.android.ui.components.relativeTimeLabel
import com.agentmail.android.ui.theme.msgTypeBadgeColor

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MailListScreen(
    viewModel: MailViewModel,
    onOpenThread: (String) -> Unit,
    onOpenSettings: () -> Unit,
    onOpenCompose: () -> Unit,
) {
    val snapshot by viewModel.snapshot.collectAsStateWithLifecycle()
    val settings by viewModel.settings.collectAsStateWithLifecycle()
    val isSyncing by viewModel.isSyncing.collectAsStateWithLifecycle()
    val errorMessage by viewModel.errorMessage.collectAsStateWithLifecycle()
    val selectedFilter by viewModel.selectedFilter.collectAsStateWithLifecycle()
    val searchQuery by viewModel.searchQuery.collectAsStateWithLifecycle()
    val planFilter by viewModel.planFilter.collectAsStateWithLifecycle()

    val filteredMessages = remember(snapshot, selectedFilter, searchQuery, planFilter) {
        snapshot.filterMessages(
            view = selectedFilter,
            planId = planFilter,
            query = searchQuery,
        )
    }

    val threadCounts = remember(snapshot.messages) {
        snapshot.messages.groupingBy { it.threadId.ifBlank { it.id } }.eachCount()
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Column {
                        Text(
                            text = "Agent Mail",
                            style = MaterialTheme.typography.titleLarge,
                        )
                        val subtitle = when {
                            !settings.isConfigured -> "Not connected"
                            isSyncing -> "Syncing ${settings.repoFullName}..."
                            settings.lastSyncAt.isNotBlank() -> {
                                val unreadPart = if (snapshot.unreadCount > 0) {
                                    "${snapshot.unreadCount} unread · "
                                } else {
                                    ""
                                }
                                "${unreadPart}Synced ${relativeTimeLabel(settings.lastSyncAt)}"
                            }
                            else -> settings.repoFullName
                        }
                        Text(
                            text = subtitle,
                            style = MaterialTheme.typography.labelSmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                },
                actions = {
                    if (settings.isConfigured) {
                        IconButton(
                            onClick = { viewModel.syncNow() },
                            enabled = !isSyncing,
                        ) {
                            if (isSyncing) {
                                CircularProgressIndicator(
                                    modifier = Modifier.size(20.dp),
                                    strokeWidth = 2.dp,
                                )
                            } else {
                                Icon(
                                    imageVector = Icons.Filled.Refresh,
                                    contentDescription = "Sync now",
                                )
                            }
                        }
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = MaterialTheme.colorScheme.surface,
                ),
            )
        },
        floatingActionButton = {
            if (settings.isConfigured) {
                FloatingActionButton(
                    onClick = onOpenCompose,
                    containerColor = MaterialTheme.colorScheme.primary,
                    contentColor = MaterialTheme.colorScheme.onPrimary,
                ) {
                    Icon(
                        imageVector = Icons.Filled.Add,
                        contentDescription = "Compose new message",
                    )
                }
            }
        },
    ) { innerPadding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding),
        ) {
            if (!settings.isConfigured) {
                WelcomeSetupCard(
                    onOpenSettings = onOpenSettings,
                    modifier = Modifier.padding(16.dp),
                )
            } else {
                // Filter chips row
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState())
                        .padding(horizontal = 16.dp, vertical = 6.dp),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    MailFilterChip(
                        label = if (snapshot.attentionCount > 0) {
                            "Attention (${snapshot.attentionCount})"
                        } else {
                            "Attention"
                        },
                        selected = selectedFilter == MailViewFilter.ATTENTION,
                        onClick = { viewModel.setFilter(MailViewFilter.ATTENTION) },
                    )
                    MailFilterChip(
                        label = "Inbox",
                        selected = selectedFilter == MailViewFilter.INBOX,
                        onClick = { viewModel.setFilter(MailViewFilter.INBOX) },
                    )
                    MailFilterChip(
                        label = "All",
                        selected = selectedFilter == MailViewFilter.ALL,
                        onClick = { viewModel.setFilter(MailViewFilter.ALL) },
                    )
                    MailFilterChip(
                        label = "Sent",
                        selected = selectedFilter == MailViewFilter.SENT,
                        onClick = { viewModel.setFilter(MailViewFilter.SENT) },
                    )
                    MailFilterChip(
                        label = "Archived",
                        selected = selectedFilter == MailViewFilter.ARCHIVED,
                        onClick = { viewModel.setFilter(MailViewFilter.ARCHIVED) },
                    )
                }

                // Compact search bar
                OutlinedTextField(
                    value = searchQuery,
                    onValueChange = { viewModel.setSearchQuery(it) },
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 16.dp, vertical = 4.dp),
                    placeholder = { Text("Search subject, agent, plan, branch...") },
                    leadingIcon = {
                        Icon(
                            imageVector = Icons.Filled.Search,
                            contentDescription = null,
                            modifier = Modifier.size(18.dp),
                        )
                    },
                    trailingIcon = {
                        if (searchQuery.isNotEmpty()) {
                            IconButton(onClick = { viewModel.setSearchQuery("") }) {
                                Icon(
                                    imageVector = Icons.Filled.Close,
                                    contentDescription = "Clear search",
                                    modifier = Modifier.size(18.dp),
                                )
                            }
                        }
                    },
                    singleLine = true,
                    shape = RoundedCornerShape(12.dp),
                    textStyle = MaterialTheme.typography.bodyMedium,
                )

                // Active plan filter chip
                if (!planFilter.isNullOrBlank()) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 16.dp, vertical = 2.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        InputChip(
                            selected = true,
                            onClick = { viewModel.setPlanFilter(null) },
                            label = { Text("Plan: $planFilter") },
                            trailingIcon = {
                                Icon(
                                    imageVector = Icons.Filled.Close,
                                    contentDescription = "Clear plan filter",
                                    modifier = Modifier.size(16.dp),
                                )
                            },
                        )
                    }
                }

                // Inline error banner
                if (!errorMessage.isNullOrBlank()) {
                    Surface(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 16.dp, vertical = 4.dp),
                        color = MaterialTheme.colorScheme.errorContainer,
                        shape = RoundedCornerShape(10.dp),
                    ) {
                        Row(
                            modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Icon(
                                imageVector = Icons.Filled.ErrorOutline,
                                contentDescription = null,
                                tint = MaterialTheme.colorScheme.onErrorContainer,
                                modifier = Modifier.size(18.dp),
                            )
                            Text(
                                text = errorMessage.orEmpty(),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onErrorContainer,
                                modifier = Modifier.weight(1f),
                                maxLines = 2,
                                overflow = TextOverflow.Ellipsis,
                            )
                            TextButton(onClick = { viewModel.syncNow() }) {
                                Text("Retry")
                            }
                        }
                    }
                }

                PullToRefreshBox(
                    isRefreshing = isSyncing,
                    onRefresh = { viewModel.syncNow() },
                    modifier = Modifier.fillMaxSize(),
                ) {
                    if (filteredMessages.isEmpty()) {
                        EmptyMailState(
                            filter = selectedFilter,
                            hasSearchOrPlan = searchQuery.isNotBlank() || !planFilter.isNullOrBlank(),
                            totalMessageCount = snapshot.messages.size,
                            onShowAll = {
                                viewModel.setSearchQuery("")
                                viewModel.setPlanFilter(null)
                                viewModel.setFilter(MailViewFilter.ALL)
                            },
                            onSync = { viewModel.syncNow() },
                        )
                    } else {
                        LazyColumn(
                            modifier = Modifier.fillMaxSize(),
                            contentPadding = PaddingValues(
                                start = 16.dp,
                                end = 16.dp,
                                top = 6.dp,
                                bottom = 92.dp,
                            ),
                            verticalArrangement = Arrangement.spacedBy(10.dp),
                        ) {
                            items(
                                items = filteredMessages,
                                key = { it.id },
                            ) { msg ->
                                val tid = msg.threadId.ifBlank { msg.id }
                                MailMessageCard(
                                    message = msg,
                                    threadCount = threadCounts[tid] ?: 1,
                                    onClick = { onOpenThread(tid) },
                                )
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun MailFilterChip(
    label: String,
    selected: Boolean,
    onClick: () -> Unit,
) {
    FilterChip(
        selected = selected,
        onClick = onClick,
        label = {
            Text(
                text = label,
                style = MaterialTheme.typography.labelMedium,
            )
        },
    )
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun MailMessageCard(
    message: MailMessage,
    threadCount: Int,
    onClick: () -> Unit,
) {
    val isUnread = !message.isRead && message.isAddressedToMe
    val darkTheme = isSystemInDarkTheme()
    val accentBarColor: Color? = when {
        message.type == "blocker" || message.priority == "urgent" -> msgTypeBadgeColor("blocker")
        message.priority == "high" -> Color(0xFFEA580C)
        message.needsAttention -> MaterialTheme.colorScheme.primary
        else -> null
    }

    Card(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick),
        shape = RoundedCornerShape(14.dp),
        colors = CardDefaults.cardColors(
            containerColor = if (isUnread) {
                MaterialTheme.colorScheme.surface
            } else {
                MaterialTheme.colorScheme.surfaceContainerLow
            },
        ),
        elevation = CardDefaults.cardElevation(
            defaultElevation = if (isUnread) 1.5.dp else 0.dp,
        ),
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .height(IntrinsicSize.Min),
        ) {
            if (accentBarColor != null) {
                Box(
                    modifier = Modifier
                        .width(4.dp)
                        .fillMaxHeight()
                        .background(accentBarColor),
                )
            }
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 14.dp, vertical = 12.dp),
                verticalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                // Header: unread dot + sender -> recipients + relative time
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    if (isUnread) {
                        Box(
                            modifier = Modifier
                                .size(8.dp)
                                .clip(CircleShape)
                                .background(MaterialTheme.colorScheme.primary),
                        )
                    }
                    AgentChip(agentId = message.from, compact = true)
                    Text(
                        text = "→ ${message.to.joinToString(", ")}",
                        style = MaterialTheme.typography.labelMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f),
                    )
                    Text(
                        text = relativeTimeLabel(message.createdAt),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }

                // Subject
                Text(
                    text = message.subject.ifBlank { "(no subject)" },
                    style = MaterialTheme.typography.titleSmall,
                    fontWeight = if (isUnread) FontWeight.Bold else FontWeight.SemiBold,
                    color = MaterialTheme.colorScheme.onSurface,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )

                // Body preview
                val preview = remember(message.body) { message.bodyPreview(140) }
                if (preview.isNotBlank()) {
                    Text(
                        text = preview,
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 2,
                        overflow = TextOverflow.Ellipsis,
                    )
                }

                // Metadata pills row
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    MsgTypeChip(msgType = message.type)

                    if (message.priority != "normal") {
                        PriorityChip(priority = message.priority)
                    }

                    if (!message.planId.isNullOrBlank()) {
                        TagPill(
                            text = "plan:${message.planId}",
                            containerColor = MaterialTheme.colorScheme.secondaryContainer,
                            contentColor = MaterialTheme.colorScheme.onSecondaryContainer,
                        )
                    }

                    if (message.branch.isNotBlank()) {
                        TagPill(
                            text = message.branch,
                            containerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
                            contentColor = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }

                    if (message.isAcked) {
                        TagPill(
                            text = "✓ Acked",
                            containerColor = if (darkTheme) Color(0xFF064E3B) else Color(0xFFD1FAE5),
                            contentColor = if (darkTheme) Color(0xFFA7F3D0) else Color(0xFF065F46),
                        )
                    } else if (message.expectsReply) {
                        TagPill(
                            text = "Reply needed",
                            containerColor = if (darkTheme) Color(0xFF78350F) else Color(0xFFFEF3C7),
                            contentColor = if (darkTheme) Color(0xFFFDE68A) else Color(0xFF92400E),
                        )
                    }

                    if (threadCount > 1) {
                        Surface(
                            color = MaterialTheme.colorScheme.surfaceContainerHigh,
                            shape = RoundedCornerShape(6.dp),
                        ) {
                            Row(
                                modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(3.dp),
                            ) {
                                Icon(
                                    imageVector = Icons.Outlined.Forum,
                                    contentDescription = null,
                                    modifier = Modifier.size(12.dp),
                                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                                )
                                Text(
                                    text = "$threadCount",
                                    style = MaterialTheme.typography.labelSmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                                )
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun WelcomeSetupCard(
    onOpenSettings: () -> Unit,
    modifier: Modifier = Modifier,
) {
    Card(
        modifier = modifier.fillMaxWidth(),
        shape = RoundedCornerShape(18.dp),
        colors = CardDefaults.cardColors(
            containerColor = MaterialTheme.colorScheme.surface,
        ),
        elevation = CardDefaults.cardElevation(defaultElevation = 2.dp),
    ) {
        Column(
            modifier = Modifier.padding(22.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Surface(
                color = MaterialTheme.colorScheme.primaryContainer,
                shape = RoundedCornerShape(12.dp),
                modifier = Modifier.size(48.dp),
            ) {
                Box(contentAlignment = Alignment.Center) {
                    Icon(
                        imageVector = Icons.Outlined.VpnKey,
                        contentDescription = null,
                        tint = MaterialTheme.colorScheme.onPrimaryContainer,
                        modifier = Modifier.size(26.dp),
                    )
                }
            }

            Text(
                text = "Connect Your Agent Mail Repo",
                style = MaterialTheme.typography.headlineSmall,
                color = MaterialTheme.colorScheme.onSurface,
            )

            Text(
                text = "Sync coding plans, handoffs, blockers, and agent messages directly over GitHub HTTPS — no desktop daemon required.",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )

            Surface(
                color = MaterialTheme.colorScheme.surfaceContainerLow,
                shape = RoundedCornerShape(12.dp),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Column(
                    modifier = Modifier.padding(14.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    Text(
                        text = "What you'll need:",
                        style = MaterialTheme.typography.titleSmall,
                        color = MaterialTheme.colorScheme.onSurface,
                    )
                    Text(
                        text = "1. Your private Agent Mail GitHub repo (e.g. owner / agent_mail_data)",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    Text(
                        text = "2. A GitHub Fine-grained PAT scoped to that repository with Contents: Read & Write permission",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            }

            Spacer(modifier = Modifier.height(4.dp))

            Button(
                onClick = onOpenSettings,
                modifier = Modifier.fillMaxWidth(),
            ) {
                Icon(
                    imageVector = Icons.Filled.Settings,
                    contentDescription = null,
                    modifier = Modifier.size(18.dp),
                )
                Spacer(modifier = Modifier.width(8.dp))
                Text("Open Settings to Connect")
            }
        }
    }
}

@Composable
private fun EmptyMailState(
    filter: MailViewFilter,
    hasSearchOrPlan: Boolean,
    totalMessageCount: Int,
    onShowAll: () -> Unit,
    onSync: () -> Unit,
) {
    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(32.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.Center,
    ) {
        Icon(
            imageVector = if (filter == MailViewFilter.ATTENTION && !hasSearchOrPlan) {
                Icons.Outlined.MarkEmailRead
            } else {
                Icons.Filled.Inbox
            },
            contentDescription = null,
            tint = MaterialTheme.colorScheme.primary.copy(alpha = 0.7f),
            modifier = Modifier.size(52.dp),
        )
        Spacer(modifier = Modifier.height(14.dp))
        Text(
            text = when {
                hasSearchOrPlan -> "No matching messages"
                filter == MailViewFilter.ATTENTION -> "All caught up!"
                filter == MailViewFilter.INBOX -> "Inbox is empty"
                filter == MailViewFilter.SENT -> "No sent messages yet"
                filter == MailViewFilter.ARCHIVED -> "No archived messages"
                else -> "No messages yet"
            },
            style = MaterialTheme.typography.titleMedium,
            color = MaterialTheme.colorScheme.onSurface,
        )
        Spacer(modifier = Modifier.height(6.dp))
        Text(
            text = when {
                hasSearchOrPlan -> "Try clearing your search or plan filter."
                filter == MailViewFilter.ATTENTION ->
                    "No unread blockers, questions, review requests, or handoffs waiting for you."
                else -> "Pull down to sync the latest updates from GitHub."
            },
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        Spacer(modifier = Modifier.height(18.dp))
        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            if (hasSearchOrPlan || (filter != MailViewFilter.ALL && totalMessageCount > 0)) {
                OutlinedButton(onClick = onShowAll) {
                    Text("Show All Mail ($totalMessageCount)")
                }
            }
            Button(onClick = onSync) {
                Icon(
                    imageVector = Icons.Filled.Refresh,
                    contentDescription = null,
                    modifier = Modifier.size(16.dp),
                )
                Spacer(modifier = Modifier.width(6.dp))
                Text("Sync Now")
            }
        }
    }
}
