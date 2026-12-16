package com.agentmail.android.ui.screens

import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Close
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.agentmail.android.data.MESSAGE_TYPES
import com.agentmail.android.data.PRIORITIES
import com.agentmail.android.ui.MailViewModel

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun ComposeSheet(
    viewModel: MailViewModel,
    initialTo: List<String> = emptyList(),
    initialPlanId: String? = null,
    onDismiss: () -> Unit,
    onSent: (threadId: String) -> Unit = {},
) {
    val snapshot by viewModel.snapshot.collectAsStateWithLifecycle()
    val isSending by viewModel.isSending.collectAsStateWithLifecycle()

    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    val suggestions = remember(snapshot) { viewModel.recipientSuggestions() }

    var selectedRecipients by remember {
        mutableStateOf(initialTo.filter { it.isNotBlank() }.distinct())
    }
    var customRecipient by remember { mutableStateOf("") }
    var ccRaw by remember { mutableStateOf("") }
    var selectedType by remember { mutableStateOf("note") }
    var selectedPriority by remember { mutableStateOf("normal") }
    var selectedPlanId by remember { mutableStateOf<String?>(initialPlanId) }
    var subject by remember { mutableStateOf("") }
    var body by remember { mutableStateOf("") }
    var expectsReply by remember { mutableStateOf(false) }

    val allRecipientOptions = remember(suggestions, selectedRecipients) {
        (suggestions + selectedRecipients).distinct()
    }

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .imePadding()
                .navigationBarsPadding()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 20.dp, vertical = 4.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            // Sheet header
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Text(
                    text = "New Message",
                    style = MaterialTheme.typography.titleLarge,
                )
                IconButton(onClick = onDismiss) {
                    Icon(
                        imageVector = Icons.Filled.Close,
                        contentDescription = "Close",
                    )
                }
            }

            HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)

            // Recipients (To)
            Text(
                text = "To",
                style = MaterialTheme.typography.labelLarge,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(6.dp),
                verticalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                allRecipientOptions.forEach { recipient ->
                    val isSelected = recipient in selectedRecipients
                    FilterChip(
                        selected = isSelected,
                        onClick = {
                            selectedRecipients = if (isSelected) {
                                selectedRecipients.filterNot { it == recipient }
                            } else {
                                selectedRecipients + recipient
                            }
                        },
                        label = {
                            Text(
                                text = recipient,
                                style = MaterialTheme.typography.labelMedium,
                            )
                        },
                    )
                }
            }

            // Custom recipient input
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                OutlinedTextField(
                    value = customRecipient,
                    onValueChange = { customRecipient = it },
                    modifier = Modifier.weight(1f),
                    placeholder = { Text("Add custom agent or @plan:<id>") },
                    singleLine = true,
                    shape = RoundedCornerShape(10.dp),
                )
                IconButton(
                    onClick = {
                        val cleaned = customRecipient.trim()
                        if (cleaned.isNotEmpty() && cleaned !in selectedRecipients) {
                            selectedRecipients = selectedRecipients + cleaned
                            customRecipient = ""
                        }
                    },
                ) {
                    Icon(Icons.Filled.Add, contentDescription = "Add recipient")
                }
            }

            // Optional Cc
            OutlinedTextField(
                value = ccRaw,
                onValueChange = { ccRaw = it },
                modifier = Modifier.fillMaxWidth(),
                label = { Text("Cc (optional, comma-separated)") },
                singleLine = true,
                shape = RoundedCornerShape(10.dp),
            )

            // Message Type
            Text(
                text = "Type",
                style = MaterialTheme.typography.labelLarge,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                MESSAGE_TYPES.forEach { type ->
                    FilterChip(
                        selected = selectedType == type,
                        onClick = { selectedType = type },
                        label = { Text(type, style = MaterialTheme.typography.labelSmall) },
                    )
                }
            }

            // Priority
            Text(
                text = "Priority",
                style = MaterialTheme.typography.labelLarge,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                PRIORITIES.forEach { priority ->
                    FilterChip(
                        selected = selectedPriority == priority,
                        onClick = { selectedPriority = priority },
                        label = { Text(priority, style = MaterialTheme.typography.labelSmall) },
                    )
                }
            }

            // Optional Plan selector
            if (snapshot.plans.isNotEmpty()) {
                Text(
                    text = "Link to Plan (optional)",
                    style = MaterialTheme.typography.labelLarge,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    FilterChip(
                        selected = selectedPlanId == null,
                        onClick = { selectedPlanId = null },
                        label = { Text("None", style = MaterialTheme.typography.labelSmall) },
                    )
                    snapshot.plans.forEach { plan ->
                        FilterChip(
                            selected = selectedPlanId == plan.id,
                            onClick = { selectedPlanId = plan.id },
                            label = { Text(plan.id, style = MaterialTheme.typography.labelSmall) },
                        )
                    }
                }
            }

            // Subject
            OutlinedTextField(
                value = subject,
                onValueChange = { subject = it },
                modifier = Modifier.fillMaxWidth(),
                label = { Text("Subject") },
                placeholder = { Text("Concise summary of the task or decision") },
                singleLine = true,
                shape = RoundedCornerShape(10.dp),
            )

            // Expects reply toggle
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = "Expects reply",
                        style = MaterialTheme.typography.bodyMedium,
                    )
                    Text(
                        text = "Highlights in recipients' Attention queue until acknowledged",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
                Switch(
                    checked = expectsReply,
                    onCheckedChange = { expectsReply = it },
                )
            }

            // Body
            OutlinedTextField(
                value = body,
                onValueChange = { body = it },
                modifier = Modifier.fillMaxWidth(),
                label = { Text("Body (Markdown supported)") },
                placeholder = { Text("Write details, context, or acceptance criteria...") },
                minLines = 4,
                maxLines = 10,
                shape = RoundedCornerShape(10.dp),
            )

            val canSend = !isSending && selectedRecipients.isNotEmpty() && subject.isNotBlank()
            Button(
                onClick = {
                    val ccList = ccRaw
                        .split(',')
                        .map { it.trim() }
                        .filter { it.isNotEmpty() }
                    viewModel.sendMessage(
                        to = selectedRecipients,
                        cc = ccList,
                        subject = subject.trim(),
                        body = body.trim(),
                        type = selectedType,
                        planId = selectedPlanId,
                        priority = selectedPriority,
                        expectsReply = expectsReply,
                        onSuccess = { sent ->
                            onDismiss()
                            onSent(sent.threadId.ifBlank { sent.id })
                        },
                    )
                },
                enabled = canSend,
                modifier = Modifier.fillMaxWidth(),
            ) {
                if (isSending) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(18.dp),
                        strokeWidth = 2.dp,
                        color = MaterialTheme.colorScheme.onPrimary,
                    )
                    Spacer(modifier = Modifier.width(8.dp))
                    Text("Sending...")
                } else {
                    Icon(
                        imageVector = Icons.AutoMirrored.Filled.Send,
                        contentDescription = null,
                        modifier = Modifier.size(18.dp),
                    )
                    Spacer(modifier = Modifier.width(8.dp))
                    Text("Send Message")
                }
            }

            Spacer(modifier = Modifier.height(12.dp))
        }
    }
}
