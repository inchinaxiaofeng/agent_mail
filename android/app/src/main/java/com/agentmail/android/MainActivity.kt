package com.agentmail.android

import android.Manifest
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Description
import androidx.compose.material.icons.filled.Group
import androidx.compose.material.icons.filled.Mail
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.outlined.Description
import androidx.compose.material.icons.outlined.Group
import androidx.compose.material.icons.outlined.MailOutline
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material3.Badge
import androidx.compose.material3.BadgedBox
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.navigation.NavGraph.Companion.findStartDestination
import androidx.navigation.NavType
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.rememberNavController
import androidx.navigation.navArgument
import com.agentmail.android.sync.NotificationHelper
import com.agentmail.android.ui.MailViewModel
import com.agentmail.android.ui.screens.ComposeSheet
import com.agentmail.android.ui.screens.MailListScreen
import com.agentmail.android.ui.screens.PeersClaimsScreen
import com.agentmail.android.ui.screens.PlanDetailScreen
import com.agentmail.android.ui.screens.PlansScreen
import com.agentmail.android.ui.screens.SettingsScreen
import com.agentmail.android.ui.screens.ThreadDetailScreen
import com.agentmail.android.ui.theme.AgentMailTheme
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow

private object Routes {
    const val MAIL = "mail"
    const val PLANS = "plans"
    const val PEERS = "peers"
    const val SETTINGS = "settings"
    const val THREAD_PATTERN = "thread/{threadId}"
    const val PLAN_PATTERN = "plan/{planId}"

    fun thread(threadId: String): String = "thread/${Uri.encode(threadId)}"
    fun plan(planId: String): String = "plan/${Uri.encode(planId)}"
}

private data class BottomTab(
    val route: String,
    val label: String,
    val selectedIcon: ImageVector,
    val unselectedIcon: ImageVector,
)

private val BOTTOM_TABS = listOf(
    BottomTab(
        route = Routes.MAIL,
        label = "Mail",
        selectedIcon = Icons.Filled.Mail,
        unselectedIcon = Icons.Outlined.MailOutline,
    ),
    BottomTab(
        route = Routes.PLANS,
        label = "Plans",
        selectedIcon = Icons.Filled.Description,
        unselectedIcon = Icons.Outlined.Description,
    ),
    BottomTab(
        route = Routes.PEERS,
        label = "Peers",
        selectedIcon = Icons.Filled.Group,
        unselectedIcon = Icons.Outlined.Group,
    ),
    BottomTab(
        route = Routes.SETTINGS,
        label = "Settings",
        selectedIcon = Icons.Filled.Settings,
        unselectedIcon = Icons.Outlined.Settings,
    ),
)

class MainActivity : ComponentActivity() {

    private val _pendingThreadId = MutableStateFlow<String?>(null)
    private val pendingThreadId = _pendingThreadId.asStateFlow()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        extractDeepLink(intent)

        setContent {
            AgentMailTheme {
                val mailViewModel: MailViewModel = viewModel()
                val deepLinkThreadId by pendingThreadId.collectAsStateWithLifecycle()

                AgentMailRoot(
                    viewModel = mailViewModel,
                    deepLinkThreadId = deepLinkThreadId,
                    onConsumeDeepLink = { _pendingThreadId.value = null },
                )
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        extractDeepLink(intent)
    }

    private fun extractDeepLink(intent: Intent?) {
        val threadId = intent?.getStringExtra(NotificationHelper.EXTRA_THREAD_ID)?.trim()
        if (!threadId.isNullOrEmpty()) {
            _pendingThreadId.value = threadId
            intent.removeExtra(NotificationHelper.EXTRA_THREAD_ID)
        }
    }
}

@Composable
private fun AgentMailRoot(
    viewModel: MailViewModel,
    deepLinkThreadId: String?,
    onConsumeDeepLink: () -> Unit,
) {
    val context = LocalContext.current
    val navController = rememberNavController()
    val snackbarHostState = remember { SnackbarHostState() }

    val snapshot by viewModel.snapshot.collectAsStateWithLifecycle()
    val settings by viewModel.settings.collectAsStateWithLifecycle()
    val snackbarMessage by viewModel.snackbarMessage.collectAsStateWithLifecycle()

    val backStackEntry by navController.currentBackStackEntryAsState()
    val currentRoute = backStackEntry?.destination?.route
    val showBottomBar = currentRoute in setOf(
        Routes.MAIL,
        Routes.PLANS,
        Routes.PEERS,
        Routes.SETTINGS,
    )

    // Compose sheet state shared across Mail, Plans, and Peers tabs
    var showComposeSheet by remember { mutableStateOf(false) }
    var composeInitialTo by remember { mutableStateOf<List<String>>(emptyList()) }
    var composeInitialPlanId by remember { mutableStateOf<String?>(null) }

    fun openCompose(initialTo: List<String> = emptyList(), initialPlanId: String? = null) {
        composeInitialTo = initialTo
        composeInitialPlanId = initialPlanId
        showComposeSheet = true
    }

    // Request POST_NOTIFICATIONS runtime permission cleanly on Android 13+ once configured
    var askedNotifPermission by rememberSaveable { mutableStateOf(false) }
    val notifPermissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission(),
    ) { _ ->
        // Handled cleanly; Settings screen also displays live permission status
    }

    LaunchedEffect(settings.isConfigured, settings.notificationsEnabled) {
        if (
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            settings.isConfigured &&
            settings.notificationsEnabled &&
            !askedNotifPermission &&
            !NotificationHelper.hasNotificationPermission(context)
        ) {
            askedNotifPermission = true
            notifPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    // Snackbar relay
    LaunchedEffect(snackbarMessage) {
        val message = snackbarMessage
        if (!message.isNullOrBlank()) {
            snackbarHostState.showSnackbar(message)
            viewModel.consumeSnackbar()
        }
    }

    // Deep-link navigation from Android notifications (cold start & onNewIntent)
    LaunchedEffect(deepLinkThreadId) {
        if (!deepLinkThreadId.isNullOrBlank()) {
            navController.navigate(Routes.thread(deepLinkThreadId)) {
                launchSingleTop = true
            }
            onConsumeDeepLink()
        }
    }

    fun navigateToTab(route: String) {
        navController.navigate(route) {
            popUpTo(navController.graph.findStartDestination().id) {
                saveState = true
            }
            launchSingleTop = true
            restoreState = true
        }
    }

    Scaffold(
        contentWindowInsets = WindowInsets(0, 0, 0, 0),
        snackbarHost = { SnackbarHost(hostState = snackbarHostState) },
        bottomBar = {
            if (showBottomBar) {
                NavigationBar {
                    BOTTOM_TABS.forEach { tab ->
                        val selected = currentRoute == tab.route
                        NavigationBarItem(
                            selected = selected,
                            onClick = { navigateToTab(tab.route) },
                            icon = {
                                val iconVector = if (selected) tab.selectedIcon else tab.unselectedIcon
                                if (tab.route == Routes.MAIL && snapshot.attentionCount > 0) {
                                    BadgedBox(
                                        badge = {
                                            Badge {
                                                val badgeText = if (snapshot.attentionCount > 99) {
                                                    "99+"
                                                } else {
                                                    snapshot.attentionCount.toString()
                                                }
                                                Text(badgeText)
                                            }
                                        },
                                    ) {
                                        Icon(iconVector, contentDescription = tab.label)
                                    }
                                } else {
                                    Icon(iconVector, contentDescription = tab.label)
                                }
                            },
                            label = { Text(tab.label) },
                        )
                    }
                }
            }
        },
    ) { innerPadding ->
        val bottomPadding = PaddingValues(bottom = innerPadding.calculateBottomPadding())
        Box(
            modifier = Modifier
                .fillMaxSize()
                .padding(bottomPadding)
                .consumeWindowInsets(bottomPadding),
        ) {
            NavHost(
                navController = navController,
                startDestination = Routes.MAIL,
            ) {
                composable(Routes.MAIL) {
                    MailListScreen(
                        viewModel = viewModel,
                        onOpenThread = { threadId ->
                            navController.navigate(Routes.thread(threadId))
                        },
                        onOpenSettings = { navigateToTab(Routes.SETTINGS) },
                        onOpenCompose = { openCompose() },
                    )
                }

                composable(Routes.PLANS) {
                    PlansScreen(
                        viewModel = viewModel,
                        onOpenPlan = { planId ->
                            navController.navigate(Routes.plan(planId))
                        },
                        onOpenSettings = { navigateToTab(Routes.SETTINGS) },
                    )
                }

                composable(Routes.PEERS) {
                    PeersClaimsScreen(
                        viewModel = viewModel,
                        onMessageAgent = { agentId ->
                            openCompose(initialTo = listOf(agentId))
                        },
                        onOpenSettings = { navigateToTab(Routes.SETTINGS) },
                    )
                }

                composable(Routes.SETTINGS) {
                    SettingsScreen(viewModel = viewModel)
                }

                composable(
                    route = Routes.THREAD_PATTERN,
                    arguments = listOf(
                        navArgument("threadId") { type = NavType.StringType },
                    ),
                ) { entry ->
                    val threadId = entry.arguments?.getString("threadId")
                        ?.let { Uri.decode(it) }
                        .orEmpty()
                    ThreadDetailScreen(
                        threadId = threadId,
                        viewModel = viewModel,
                        onBack = { navController.popBackStack() },
                        onOpenPlan = { planId ->
                            navController.navigate(Routes.plan(planId))
                        },
                    )
                }

                composable(
                    route = Routes.PLAN_PATTERN,
                    arguments = listOf(
                        navArgument("planId") { type = NavType.StringType },
                    ),
                ) { entry ->
                    val planId = entry.arguments?.getString("planId")
                        ?.let { Uri.decode(it) }
                        .orEmpty()
                    PlanDetailScreen(
                        planId = planId,
                        viewModel = viewModel,
                        onBack = { navController.popBackStack() },
                        onOpenThread = { threadId ->
                            navController.navigate(Routes.thread(threadId))
                        },
                        onComposeForPlan = { id ->
                            openCompose(
                                initialTo = listOf("@plan:$id"),
                                initialPlanId = id,
                            )
                        },
                    )
                }
            }
        }
    }

    if (showComposeSheet) {
        ComposeSheet(
            viewModel = viewModel,
            initialTo = composeInitialTo,
            initialPlanId = composeInitialPlanId,
            onDismiss = { showComposeSheet = false },
            onSent = { threadId ->
                navController.navigate(Routes.thread(threadId))
            },
        )
    }
}
