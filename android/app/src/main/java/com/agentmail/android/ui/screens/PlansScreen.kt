package com.agentmail.android.ui.screens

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
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Edit
import androidx.compose.material.icons.filled.MailOutline
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.outlined.Description
import androidx.compose.material.icons.outlined.Forum
import androidx.compose.material.icons.outlined.Lock
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ExtendedFloatingActionButton
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FloatingActionButton
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Tab
import androidx.compose.material3.TabRow
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.agentmail.android.data.CodingPlan
import com.agentmail.android.data.FileClaim
import com.agentmail.android.data.MailMessage
import com.agentmail.android.data.PLAN_STATUSES
import com.agentmail.android.data.PlanUpdate
import com.agentmail.android.ui.MailViewModel
import com.agentmail.android.ui.components.AgentChip
import com.agentmail.android.ui.components.MarkdownView
import com.agentmail.android.ui.components.MsgTypeChip
import com.agentmail.android.ui.components.PlanStatusChip
import com.agentmail.android.ui.components.TagPill
import com.agentmail.android.ui.components.detailedTimeLabel
import com.agentmail.android.ui.components.formatRemainingTtl
import com.agentmail.android.ui.components.relativeTimeLabel
import com.agentmail.android.ui.theme.planStatusBadgeColors

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PlansScreen(
    viewModel: MailViewModel,
    onOpenPlan: (String) -> Unit,
    onOpenSettings: () -> Unit,
) {
    val snapshot by viewModel.snapshot.collectAsStateWithLifecycle()
    val settings by viewModel.settings.collectAsStateWithLifecycle()
    val isSyncing by viewModel.isSyncing.collectAsStateWithLifecycle()
    val isSending by viewModel.isSending.collectAsStateWithLifecycle()

    var selectedTab by rememberSaveable { mutableIntStateOf(0) }
    var showCreateDialog by remember { mutableStateOf(false) }

    val tabs = listOf("Active", "All", "Done")
    val filteredPlans = remember(snapshot.plans, selectedTab) {
        when (selectedTab) {
            0 -> snapshot.plans.filter { it.status == "active" || it.status == "paused" }
            2 -> snapshot.plans.filter { it.status == "done" || it.status == "archived" }
            else -> snapshot.plans
        }
    }

    val threadCountByPlan = remember(snapshot.messages) {
        snapshot.messages
            .filter { !it.planId.isNullOrBlank() }
            .groupBy { it.planId!! }
            .mapValues { (_, msgs) -> msgs.map { it.threadId.ifBlank { it.id } }.distinct().size }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Column {
                        Text("Coding Plans", style = MaterialTheme.typography.titleLarge)
                        Text(
                            text = "${snapshot.activePlans.size} active · ${snapshot.plans.size} total",
                            style = MaterialTheme.typography.labelSmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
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
                                    modifier = Modifier.size(18.dp),
                                    strokeWidth = 2.dp,
                                )
                            } else {
                                Icon(Icons.Filled.Refresh, contentDescription = "Sync")
                            }
                        }
                    }
                },
            )
        },
        floatingActionButton = {
            if (settings.isConfigured) {
                FloatingActionButton(
                    onClick = { showCreateDialog = true },
                    containerColor = MaterialTheme.colorScheme.primary,
                    contentColor = MaterialTheme.colorScheme.onPrimary,
                ) {
                    Icon(Icons.Filled.Add, contentDescription = "New Plan")
                }
            }
        },
    ) { innerPadding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding),
        ) {
            TabRow(selectedTabIndex = selectedTab) {
                tabs.forEachIndexed { index, title ->
                    Tab(
                        selected = selectedTab == index,
                        onClick = { selectedTab = index },
                        text = { Text(title) },
                    )
                }
            }

            if (!settings.isConfigured) {
                Box(
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(24.dp),
                    contentAlignment = Alignment.Center,
                ) {
                    Column(
                        horizontalAlignment = Alignment.CenterHorizontally,
                        verticalArrangement = Arrangement.spacedBy(12.dp),
                    ) {
                        Text(
                            text = "Connect GitHub in Settings to view and coordinate plans",
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                        Button(onClick = onOpenSettings) {
                            Text("Open Settings")
                        }
                    }
                }
            } else {
                PullToRefreshBox(
                    isRefreshing = isSyncing,
                    onRefresh = { viewModel.syncNow() },
                    modifier = Modifier.fillMaxSize(),
                ) {
                    if (filteredPlans.isEmpty()) {
                        Box(
                            modifier = Modifier
                                .fillMaxSize()
                                .padding(32.dp),
                            contentAlignment = Alignment.Center,
                        ) {
                            Column(
                                horizontalAlignment = Alignment.CenterHorizontally,
                                verticalArrangement = Arrangement.spacedBy(10.dp),
                            ) {
                                Icon(
                                    imageVector = Icons.Outlined.Description,
                                    contentDescription = null,
                                    modifier = Modifier.size(48.dp),
                                    tint = MaterialTheme.colorScheme.primary.copy(alpha = 0.7f),
                                )
                                Text(
                                    text = when (selectedTab) {
                                        0 -> "No active plans"
                                        2 -> "No completed plans"
                                        else -> "No coding plans yet"
                                    },
                                    style = MaterialTheme.typography.titleMedium,
                                )
                                OutlinedButton(onClick = { showCreateDialog = true }) {
                                    Icon(
                                        Icons.Filled.Add,
                                        contentDescription = null,
                                        modifier = Modifier.size(16.dp),
                                    )
                                    Spacer(modifier = Modifier.width(6.dp))
                                    Text("Create Plan")
                                }
                            }
                        }
                    } else {
                        LazyColumn(
                            modifier = Modifier.fillMaxSize(),
                            contentPadding = PaddingValues(
                                start = 16.dp,
                                end = 16.dp,
                                top = 12.dp,
                                bottom = 92.dp,
                            ),
                            verticalArrangement = Arrangement.spacedBy(10.dp),
                        ) {
                            items(items = filteredPlans, key = { it.id }) { plan ->
                                PlanSummaryCard(
                                    plan = plan,
                                    threadCount = threadCountByPlan[plan.id] ?: 0,
                                    onClick = { onOpenPlan(plan.id) },
                                )
                            }
                        }
                    }
                }
            }
        }
    }

    if (showCreateDialog) {
        CreatePlanDialog(
            isSending = isSending,
            onDismiss = { showCreateDialog = false },
            onCreate = { title, planId, repo, branch, participants, body ->
                viewModel.createPlan(
                    title = title,
                    planId = planId,
                    body = body,
                    repo = repo,
                    branch = branch,
                    participants = participants,
                    onSuccess = { created ->
                        showCreateDialog = false
                        onOpenPlan(created.id)
                    },
                )
            },
        )
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun PlanSummaryCard(
    plan: CodingPlan,
    threadCount: Int,
    onClick: () -> Unit,
) {
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick),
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
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                PlanStatusChip(status = plan.status)
                Text(
                    text = relativeTimeLabel(plan.updatedAt.ifBlank { plan.createdAt }),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }

            Text(
                text = plan.title.ifBlank { plan.id },
                style = MaterialTheme.typography.titleMedium,
                color = MaterialTheme.colorScheme.onSurface,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis,
            )

            Text(
                text = plan.id,
                style = MaterialTheme.typography.labelSmall.copy(fontFamily = FontFamily.Monospace),
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )

            if (plan.participants.isNotEmpty()) {
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    plan.participants.forEach { participant ->
                        AgentChip(agentId = participant, compact = true)
                    }
                }
            }

            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(6.dp),
                verticalArrangement = Arrangement.spacedBy(4.dp),
            ) {
                if (plan.branch.isNotBlank()) {
                    TagPill(
                        text = plan.branch,
                        containerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
                        contentColor = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
                TagPill(
                    text = "${plan.updates.size} update${if (plan.updates.size == 1) "" else "s"}",
                    containerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
                    contentColor = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                if (threadCount > 0) {
                    TagPill(
                        text = "$threadCount thread${if (threadCount == 1) "" else "s"}",
                        containerColor = MaterialTheme.colorScheme.secondaryContainer,
                        contentColor = MaterialTheme.colorScheme.onSecondaryContainer,
                    )
                }
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun PlanDetailScreen(
    planId: String,
    viewModel: MailViewModel,
    onBack: () -> Unit,
    onOpenThread: (String) -> Unit,
    onComposeForPlan: (String) -> Unit,
) {
    val snapshot by viewModel.snapshot.collectAsStateWithLifecycle()
    val isSyncing by viewModel.isSyncing.collectAsStateWithLifecycle()
    val isSending by viewModel.isSending.collectAsStateWithLifecycle()

    val plan = remember(snapshot.plans, planId) { snapshot.planById(planId) }
    val activeClaims = remember(snapshot.claims, planId) {
        snapshot.activeClaims.filter { it.planId == planId }
    }
    val linkedThreads = remember(snapshot.messages, planId) {
        snapshot.messages
            .filter { it.planId == planId }
            .groupBy { it.threadId.ifBlank { it.id } }
            .values
            .map { msgs ->
                val sorted = msgs.sortedWith(compareBy<MailMessage> { it.id }.thenBy { it.createdAt })
                sorted.last() to sorted.size
            }
            .sortedByDescending { it.first.id }
    }

    var showUpdateDialog by remember { mutableStateOf(false) }

    Scaffold(
        topBar = {
            TopAppBar(
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back")
                    }
                },
                title = {
                    Column {
                        Text(
                            text = plan?.title?.ifBlank { planId } ?: planId,
                            style = MaterialTheme.typography.titleMedium,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                        Text(
                            text = planId,
                            style = MaterialTheme.typography.labelSmall.copy(fontFamily = FontFamily.Monospace),
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                },
                actions = {
                    if (plan != null) {
                        IconButton(onClick = { onComposeForPlan(plan.id) }) {
                            Icon(
                                imageVector = Icons.Filled.MailOutline,
                                contentDescription = "Message plan participants",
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
                            Icon(Icons.Filled.Refresh, contentDescription = "Sync")
                        }
                    }
                },
            )
        },
        floatingActionButton = {
            if (plan != null) {
                ExtendedFloatingActionButton(
                    onClick = { showUpdateDialog = true },
                    icon = { Icon(Icons.Filled.Edit, contentDescription = null) },
                    text = { Text("Post Update") },
                )
            }
        },
    ) { innerPadding ->
        if (plan == null) {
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
                    Text("Plan '$planId' not found", style = MaterialTheme.typography.titleMedium)
                    OutlinedButton(onClick = { viewModel.syncNow() }) {
                        Text("Sync from GitHub")
                    }
                }
            }
        } else {
            LazyColumn(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(innerPadding),
                contentPadding = PaddingValues(
                    start = 16.dp,
                    end = 16.dp,
                    top = 10.dp,
                    bottom = 96.dp,
                ),
                verticalArrangement = Arrangement.spacedBy(14.dp),
            ) {
                // Overview card
                item(key = "overview") {
                    Card(
                        modifier = Modifier.fillMaxWidth(),
                        shape = RoundedCornerShape(14.dp),
                        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
                        elevation = CardDefaults.cardElevation(defaultElevation = 1.dp),
                    ) {
                        Column(
                            modifier = Modifier.padding(14.dp),
                            verticalArrangement = Arrangement.spacedBy(10.dp),
                        ) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.SpaceBetween,
                            ) {
                                PlanStatusChip(status = plan.status)
                                Text(
                                    text = "Updated ${relativeTimeLabel(plan.updatedAt.ifBlank { plan.createdAt })}",
                                    style = MaterialTheme.typography.labelSmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                                )
                            }

                            if (plan.repo.isNotBlank() || plan.branch.isNotBlank()) {
                                FlowRow(
                                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                                    verticalArrangement = Arrangement.spacedBy(4.dp),
                                ) {
                                    if (plan.repo.isNotBlank()) {
                                        TagPill(
                                            text = plan.repo,
                                            containerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
                                            contentColor = MaterialTheme.colorScheme.onSurfaceVariant,
                                        )
                                    }
                                    if (plan.branch.isNotBlank()) {
                                        TagPill(
                                            text = plan.branch,
                                            containerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
                                            contentColor = MaterialTheme.colorScheme.onSurfaceVariant,
                                        )
                                    }
                                }
                            }

                            if (plan.participants.isNotEmpty()) {
                                Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                                    Text(
                                        text = "Participants",
                                        style = MaterialTheme.typography.labelMedium,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    )
                                    FlowRow(
                                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                                        verticalArrangement = Arrangement.spacedBy(6.dp),
                                    ) {
                                        plan.participants.forEach { participant ->
                                            AgentChip(agentId = participant, compact = true)
                                        }
                                    }
                                }
                            }

                            if (plan.body.isNotBlank()) {
                                HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
                                MarkdownView(
                                    markdown = plan.body,
                                    modifier = Modifier.fillMaxWidth(),
                                )
                            }
                        }
                    }
                }

                // Active file claims for this plan
                if (activeClaims.isNotEmpty()) {
                    item(key = "claims_header") {
                        SectionHeader(
                            title = "Active File Claims (${activeClaims.size})",
                        )
                    }
                    items(items = activeClaims, key = { "claim_${it.id}" }) { claim ->
                        PlanClaimMiniCard(claim = claim)
                    }
                }

                // Chronological updates timeline
                item(key = "updates_header") {
                    SectionHeader(title = "Plan Updates (${plan.updates.size})")
                }
                if (plan.updates.isEmpty()) {
                    item(key = "updates_empty") {
                        Text(
                            text = "No updates posted yet.",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                } else {
                    items(items = plan.updates, key = { "upd_${it.id}" }) { update ->
                        PlanUpdateCard(update = update)
                    }
                }

                // Linked mail threads
                item(key = "threads_header") {
                    SectionHeader(title = "Linked Mail Threads (${linkedThreads.size})")
                }
                if (linkedThreads.isEmpty()) {
                    item(key = "threads_empty") {
                        Text(
                            text = "No mail threads linked to this plan yet.",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                } else {
                    items(items = linkedThreads, key = { "thread_${it.first.id}" }) { (latest, count) ->
                        val tid = latest.threadId.ifBlank { latest.id }
                        LinkedThreadCard(
                            latestMessage = latest,
                            messageCount = count,
                            onClick = { onOpenThread(tid) },
                        )
                    }
                }
            }
        }
    }

    if (showUpdateDialog && plan != null) {
        PostPlanUpdateDialog(
            plan = plan,
            isSending = isSending,
            onDismiss = { showUpdateDialog = false },
            onSubmit = { note, newStatus, addedParticipants ->
                viewModel.postPlanUpdate(
                    planId = plan.id,
                    note = note,
                    status = newStatus,
                    addParticipants = addedParticipants,
                    onSuccess = { showUpdateDialog = false },
                )
            },
        )
    }
}

@Composable
private fun SectionHeader(title: String) {
    Text(
        text = title,
        style = MaterialTheme.typography.titleSmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
        modifier = Modifier.padding(top = 4.dp),
    )
}

@Composable
private fun PlanClaimMiniCard(claim: FileClaim) {
    Surface(
        modifier = Modifier.fillMaxWidth(),
        color = MaterialTheme.colorScheme.surfaceContainerLow,
        shape = RoundedCornerShape(12.dp),
    ) {
        Column(
            modifier = Modifier.padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    Icon(
                        imageVector = Icons.Outlined.Lock,
                        contentDescription = null,
                        modifier = Modifier.size(15.dp),
                        tint = MaterialTheme.colorScheme.primary,
                    )
                    AgentChip(agentId = claim.agentId, node = claim.node, compact = true)
                }
                Text(
                    text = formatRemainingTtl(claim.remainingSeconds),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.primary,
                )
            }
            claim.paths.forEach { path ->
                Text(
                    text = path,
                    style = MaterialTheme.typography.bodySmall.copy(fontFamily = FontFamily.Monospace),
                    color = MaterialTheme.colorScheme.onSurface,
                )
            }
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun PlanUpdateCard(update: PlanUpdate) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(12.dp),
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
        elevation = CardDefaults.cardElevation(defaultElevation = 0.5.dp),
    ) {
        Column(
            modifier = Modifier.padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                AgentChip(agentId = update.agentId, node = update.node, compact = true)
                Text(
                    text = detailedTimeLabel(update.createdAt),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }

            if (!update.status.isNullOrBlank() || update.addParticipants.isNotEmpty()) {
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    if (!update.status.isNullOrBlank()) {
                        val stColors = planStatusBadgeColors(update.status, isSystemInDarkTheme())
                        TagPill(
                            text = "→ ${update.status}",
                            containerColor = stColors.container,
                            contentColor = stColors.content,
                        )
                    }
                    if (update.addParticipants.isNotEmpty()) {
                        TagPill(
                            text = "+ ${update.addParticipants.joinToString(", ")}",
                            containerColor = MaterialTheme.colorScheme.secondaryContainer,
                            contentColor = MaterialTheme.colorScheme.onSecondaryContainer,
                        )
                    }
                }
            }

            if (update.note.isNotBlank()) {
                MarkdownView(markdown = update.note)
            }
        }
    }
}

@Composable
private fun LinkedThreadCard(
    latestMessage: MailMessage,
    messageCount: Int,
    onClick: () -> Unit,
) {
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick),
        shape = RoundedCornerShape(12.dp),
        colors = CardDefaults.cardColors(
            containerColor = MaterialTheme.colorScheme.surfaceContainerLow,
        ),
    ) {
        Column(
            modifier = Modifier.padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    AgentChip(agentId = latestMessage.from, compact = true)
                    MsgTypeChip(msgType = latestMessage.type)
                }
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    Icon(
                        imageVector = Icons.Outlined.Forum,
                        contentDescription = null,
                        modifier = Modifier.size(13.dp),
                        tint = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    Text(
                        text = "$messageCount · ${relativeTimeLabel(latestMessage.createdAt)}",
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            }
            Text(
                text = latestMessage.subject.ifBlank { "(no subject)" },
                style = MaterialTheme.typography.titleSmall,
                fontWeight = FontWeight.SemiBold,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
            val preview = remember(latestMessage.body) { latestMessage.bodyPreview(100) }
            if (preview.isNotBlank()) {
                Text(
                    text = preview,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )
            }
        }
    }
}

@Composable
private fun CreatePlanDialog(
    isSending: Boolean,
    onDismiss: () -> Unit,
    onCreate: (
        title: String,
        planId: String?,
        repo: String,
        branch: String,
        participants: List<String>,
        body: String,
    ) -> Unit,
) {
    var title by remember { mutableStateOf("") }
    var customPlanId by remember { mutableStateOf("") }
    var repo by remember { mutableStateOf("") }
    var branch by remember { mutableStateOf("") }
    var participantsRaw by remember { mutableStateOf("agy, cc, codex") }
    var body by remember { mutableStateOf("") }

    AlertDialog(
        onDismissRequest = { if (!isSending) onDismiss() },
        title = { Text("New Coding Plan") },
        text = {
            Column(
                modifier = Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                OutlinedTextField(
                    value = title,
                    onValueChange = { title = it },
                    label = { Text("Title *") },
                    placeholder = { Text("e.g. Auth Token Refresh Refactor") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = customPlanId,
                    onValueChange = { customPlanId = it },
                    label = { Text("Plan ID (optional slug)") },
                    placeholder = { Text("Auto-generated from title if blank") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = participantsRaw,
                    onValueChange = { participantsRaw = it },
                    label = { Text("Participants (comma-separated)") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = repo,
                        onValueChange = { repo = it },
                        label = { Text("Repo") },
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                    OutlinedTextField(
                        value = branch,
                        onValueChange = { branch = it },
                        label = { Text("Branch") },
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                }
                OutlinedTextField(
                    value = body,
                    onValueChange = { body = it },
                    label = { Text("Plan Details (Markdown)") },
                    minLines = 3,
                    maxLines = 6,
                    modifier = Modifier.fillMaxWidth(),
                )
            }
        },
        confirmButton = {
            Button(
                onClick = {
                    val participants = participantsRaw
                        .split(',')
                        .map { it.trim() }
                        .filter { it.isNotEmpty() }
                    onCreate(
                        title.trim(),
                        customPlanId.trim().ifBlank { null },
                        repo.trim(),
                        branch.trim(),
                        participants,
                        body.trim(),
                    )
                },
                enabled = !isSending && title.isNotBlank(),
            ) {
                Text(if (isSending) "Creating..." else "Create")
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss, enabled = !isSending) {
                Text("Cancel")
            }
        },
    )
}

@Composable
private fun PostPlanUpdateDialog(
    plan: CodingPlan,
    isSending: Boolean,
    onDismiss: () -> Unit,
    onSubmit: (note: String, status: String?, addParticipants: List<String>) -> Unit,
) {
    var note by remember { mutableStateOf("") }
    var selectedStatus by remember { mutableStateOf<String?>(null) }
    var addParticipantsRaw by remember { mutableStateOf("") }

    AlertDialog(
        onDismissRequest = { if (!isSending) onDismiss() },
        title = { Text("Update ${plan.id}") },
        text = {
            Column(
                modifier = Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                Text(
                    text = "Change status (current: ${plan.status})",
                    style = MaterialTheme.typography.labelMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    FilterChip(
                        selected = selectedStatus == null,
                        onClick = { selectedStatus = null },
                        label = { Text("Unchanged") },
                    )
                    PLAN_STATUSES.forEach { st ->
                        FilterChip(
                            selected = selectedStatus == st,
                            onClick = { selectedStatus = st },
                            label = { Text(st) },
                        )
                    }
                }

                OutlinedTextField(
                    value = addParticipantsRaw,
                    onValueChange = { addParticipantsRaw = it },
                    label = { Text("Add participants (optional)") },
                    placeholder = { Text("e.g. codex, reviewer") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )

                OutlinedTextField(
                    value = note,
                    onValueChange = { note = it },
                    label = { Text("Progress note (Markdown)") },
                    placeholder = { Text("Decisions made, milestones finished, blockers...") },
                    minLines = 3,
                    maxLines = 6,
                    modifier = Modifier.fillMaxWidth(),
                )
            }
        },
        confirmButton = {
            val participants = addParticipantsRaw
                .split(',')
                .map { it.trim() }
                .filter { it.isNotEmpty() }
            val canSubmit = !isSending &&
                (note.isNotBlank() || selectedStatus != null || participants.isNotEmpty())
            Button(
                onClick = { onSubmit(note.trim(), selectedStatus, participants) },
                enabled = canSubmit,
            ) {
                Text(if (isSending) "Posting..." else "Post Update")
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss, enabled = !isSending) {
                Text("Cancel")
            }
        },
    )
}
