package com.agentmail.android

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.lifecycleScope
import androidx.webkit.WebViewAssetLoader
import com.agentmail.android.bridge.AgentMailBridge
import com.agentmail.android.bridge.BridgeHost
import com.agentmail.android.ota.OtaBundleManager
import com.agentmail.android.sync.NotificationHelper
import java.io.File
import java.io.FileInputStream
import java.util.Locale
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

/**
 * Full-screen hybrid WebView host activity for Agent Mail Mobile.
 *
 * Serves the UI from `https://appassets.androidplatform.net/bundle/` via [WebViewAssetLoader],
 * preferring a validated OTA bundle from [OtaBundleManager] and transparently falling back to
 * the APK's built-in `assets/mobile_web/` bundle. Includes a 5-second crash-rollback watchdog,
 * silent background OTA check, secure async JSBridge (`AgentMailNative`), hardware back handling,
 * notification deep-linking, and Android 13+ runtime notification permissions.
 */
class MainActivity : ComponentActivity(), BridgeHost {

    private lateinit var app: AgentMailApp
    private lateinit var rootContainer: FrameLayout
    private lateinit var webView: WebView
    private lateinit var bridge: AgentMailBridge
    private lateinit var assetLoader: WebViewAssetLoader

    private val mainHandler = Handler(Looper.getMainLooper())

    @Volatile
    private var activeLoadedBundleDir: File? = null

    @Volatile
    private var activeLoadedBundleSha: String = ""

    @Volatile
    private var activeLoadedBundleSource: String = OtaBundleManager.SOURCE_BUILTIN

    private var isBundleReady: Boolean = false
    private var hasRunLaunchAutoCheck: Boolean = false
    private var pendingThreadId: String? = null
    private var watchdogRunnable: Runnable? = null

    private var pendingPermissionDeferred: CompletableDeferred<Boolean>? = null
    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        pendingPermissionDeferred?.complete(granted)
        pendingPermissionDeferred = null
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        app = application as AgentMailApp
        extractDeepLink(intent, dispatchIfReady = false)

        val isDark = isNightModeActive()
        val surfaceColor = if (isDark) COLOR_BG_DARK else COLOR_BG_LIGHT

        configureSystemBarAppearance(isDark)

        rootContainer = FrameLayout(this).apply {
            setBackgroundColor(surfaceColor)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            )
        }

        if (BuildConfig.DEBUG) {
            WebView.setWebContentsDebuggingEnabled(true)
        }

        webView = WebView(this).apply {
            setBackgroundColor(surfaceColor)
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            )
            overScrollMode = WebView.OVER_SCROLL_NEVER
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                databaseEnabled = true
                allowFileAccess = false
                allowContentAccess = false
                @Suppress("DEPRECATION")
                allowFileAccessFromFileURLs = false
                @Suppress("DEPRECATION")
                allowUniversalAccessFromFileURLs = false
                mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
                cacheMode = WebSettings.LOAD_NO_CACHE
                builtInZoomControls = false
                displayZoomControls = false
                useWideViewPort = true
                loadWithOverviewMode = true
                textZoom = 100
            }
        }

        rootContainer.addView(webView)
        setContentView(rootContainer)

        ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { view, windowInsets ->
            val insets = windowInsets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime(),
            )
            view.setPadding(insets.left, insets.top, insets.right, insets.bottom)
            WindowInsetsCompat.CONSUMED
        }

        assetLoader = WebViewAssetLoader.Builder()
            .setDomain(APP_ASSETS_HOST)
            .addPathHandler(BUNDLE_PATH_PREFIX, BundlePathHandler())
            .build()

        bridge = AgentMailBridge(
            context = this,
            app = app,
            webView = webView,
            scope = lifecycleScope,
            host = this,
        )
        webView.addJavascriptInterface(bridge, JS_INTERFACE_NAME)

        webView.webChromeClient = object : WebChromeClient() {
            override fun onConsoleMessage(consoleMessage: ConsoleMessage?): Boolean {
                if (BuildConfig.DEBUG && consoleMessage != null) {
                    Log.d(
                        TAG,
                        "WebView[${consoleMessage.messageLevel()}] " +
                            "${consoleMessage.sourceId()}:${consoleMessage.lineNumber()} " +
                            consoleMessage.message(),
                    )
                }
                return super.onConsoleMessage(consoleMessage)
            }
        }

        webView.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(
                view: WebView,
                request: WebResourceRequest,
            ): WebResourceResponse? = assetLoader.shouldInterceptRequest(request.url)

            override fun shouldOverrideUrlLoading(
                view: WebView,
                request: WebResourceRequest,
            ): Boolean {
                val uri = request.url ?: return false
                val scheme = uri.scheme?.lowercase(Locale.ROOT).orEmpty()
                val host = uri.host?.lowercase(Locale.ROOT).orEmpty()

                if (scheme == "https" && host == APP_ASSETS_HOST) {
                    return false
                }

                if (scheme == "http" || scheme == "https" || scheme == "mailto") {
                    openExternalUri(uri)
                    return true
                }
                return true
            }

            override fun onReceivedError(
                view: WebView,
                request: WebResourceRequest,
                error: WebResourceError,
            ) {
                super.onReceivedError(view, request, error)
                if (request.isForMainFrame &&
                    activeLoadedBundleSource == OtaBundleManager.SOURCE_OTA &&
                    activeLoadedBundleSha.isNotBlank() &&
                    !isBundleReady
                ) {
                    Log.w(
                        TAG,
                        "Main frame error loading OTA bundle $activeLoadedBundleSha: " +
                            "${error.errorCode} ${error.description}; rolling back",
                    )
                    triggerWatchdogRollback(activeLoadedBundleSha)
                }
            }
        }

        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    if (!isBundleReady) {
                        finish()
                        return
                    }
                    webView.evaluateJavascript(
                        "(function(){ try { return window.__agentMailHandleBack ? window.__agentMailHandleBack() : 'exit'; } catch (e) { return 'exit'; } })();",
                    ) { rawResult ->
                        val cleaned = rawResult?.trim()?.trim('"')
                        if (cleaned == null || cleaned == "exit" || cleaned == "null" || cleaned == "undefined") {
                            finish()
                        }
                    }
                }
            },
        )

        loadCurrentBundle()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        extractDeepLink(intent, dispatchIfReady = true)
    }

    override fun onDestroy() {
        cancelWatchdog()
        pendingPermissionDeferred?.cancel()
        pendingPermissionDeferred = null
        if (::bridge.isInitialized) {
            bridge.destroy()
        }
        if (::webView.isInitialized) {
            webView.removeJavascriptInterface(JS_INTERFACE_NAME)
            rootContainer.removeView(webView)
            webView.stopLoading()
            webView.destroy()
        }
        super.onDestroy()
    }

    // ------------------------------------------------------------------
    // BridgeHost Implementation
    // ------------------------------------------------------------------

    override fun onBundleReady() {
        cancelWatchdog()
        isBundleReady = true
        maybeRunSilentOtaAutoCheck()
    }

    override fun consumePendingThreadId(): String? {
        val threadId = pendingThreadId
        pendingThreadId = null
        return threadId
    }

    override suspend fun requestNotificationPermission(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return true
        if (NotificationHelper.hasNotificationPermission(this)) return true

        return withContext(Dispatchers.Main) {
            pendingPermissionDeferred?.cancel()
            val deferred = CompletableDeferred<Boolean>()
            pendingPermissionDeferred = deferred
            notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            deferred.await()
        }
    }

    override fun reloadBundle() {
        loadCurrentBundle()
    }

    // ------------------------------------------------------------------
    // Bundle Loading, Crash-Rollback Watchdog & Silent OTA Auto-Check
    // ------------------------------------------------------------------

    private fun loadCurrentBundle() {
        cancelWatchdog()
        isBundleReady = false

        val otaStatus = app.otaBundleManager.getStatus()
        val otaDir = app.otaBundleManager.getActiveBundleDir()

        if (otaDir != null && otaStatus.bundleSource == OtaBundleManager.SOURCE_OTA && otaStatus.bundleSha.isNotBlank()) {
            activeLoadedBundleDir = otaDir
            activeLoadedBundleSha = otaStatus.bundleSha
            activeLoadedBundleSource = OtaBundleManager.SOURCE_OTA
            armWatchdog(otaStatus.bundleSha)
        } else {
            activeLoadedBundleDir = null
            activeLoadedBundleSha = ""
            activeLoadedBundleSource = OtaBundleManager.SOURCE_BUILTIN
        }

        webView.clearCache(true)
        webView.loadUrl(BUNDLE_ENTRY_URL)
    }

    private fun armWatchdog(expectedSha: String) {
        cancelWatchdog()
        val runnable = Runnable {
            if (!isBundleReady &&
                activeLoadedBundleSource == OtaBundleManager.SOURCE_OTA &&
                activeLoadedBundleSha == expectedSha
            ) {
                Log.w(
                    TAG,
                    "OTA bundle $expectedSha did not call markBundleReady() within " +
                        "${WATCHDOG_TIMEOUT_MS}ms; blacklisting and rolling back",
                )
                triggerWatchdogRollback(expectedSha)
            }
        }
        watchdogRunnable = runnable
        mainHandler.postDelayed(runnable, WATCHDOG_TIMEOUT_MS)
    }

    private fun cancelWatchdog() {
        watchdogRunnable?.let { mainHandler.removeCallbacks(it) }
        watchdogRunnable = null
    }

    private fun triggerWatchdogRollback(failedSha: String) {
        cancelWatchdog()
        app.otaBundleManager.markCurrentBundleFailed(failedSha)
        loadCurrentBundle()
    }

    private fun maybeRunSilentOtaAutoCheck() {
        if (hasRunLaunchAutoCheck) return
        val settings = app.settingsStore.getSettings()
        if (!settings.otaAutoCheck) return
        hasRunLaunchAutoCheck = true

        lifecycleScope.launch(Dispatchers.IO) {
            try {
                val result = app.otaBundleManager.checkAndDownloadUpdate(
                    settings = settings,
                    apply = true,
                )
                if (result.updated) {
                    bridge.pushNativeEvent(
                        eventName = "otaUpdated",
                        payload = bridge.serializeOtaCheckResult(result),
                    )
                }
            } catch (error: Exception) {
                Log.d(TAG, "Silent OTA auto-check skipped: ${error.message}")
            }
        }
    }

    private fun extractDeepLink(intent: Intent?, dispatchIfReady: Boolean) {
        val threadId = intent?.getStringExtra(NotificationHelper.EXTRA_THREAD_ID)?.trim()
        if (threadId.isNullOrEmpty()) return
        intent.removeExtra(NotificationHelper.EXTRA_THREAD_ID)

        if (dispatchIfReady && isBundleReady && ::bridge.isInitialized) {
            bridge.pushNativeEvent(
                eventName = "openThread",
                payload = buildJsonObject { put("threadId", threadId) },
            )
        } else {
            pendingThreadId = threadId
        }
    }

    private fun openExternalUri(uri: Uri) {
        runCatching {
            val viewIntent = Intent(Intent.ACTION_VIEW, uri).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            startActivity(viewIntent)
        }.onFailure { error ->
            Log.w(TAG, "Unable to open external URI $uri: ${error.message}")
        }
    }

    private fun isNightModeActive(): Boolean {
        val uiMode = resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK
        return uiMode == Configuration.UI_MODE_NIGHT_YES
    }

    private fun configureSystemBarAppearance(isDark: Boolean) {
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = !isDark
        controller.isAppearanceLightNavigationBars = !isDark
    }

    // ------------------------------------------------------------------
    // WebViewAssetLoader Custom PathHandler (OTA -> Built-in Fallback)
    // ------------------------------------------------------------------

    private inner class BundlePathHandler : WebViewAssetLoader.PathHandler {
        override fun handle(path: String): WebResourceResponse? {
            val cleanPath = sanitizeRequestedPath(path) ?: return null
            val mimeType = guessMimeType(cleanPath)
            val encoding = if (isTextMime(mimeType)) "UTF-8" else null
            val headers = mapOf("Cache-Control" to "no-store, no-cache, must-revalidate")

            // 1. Prefer active OTA bundle directory with strict canonical path containment check
            val otaDir = activeLoadedBundleDir
            if (otaDir != null) {
                try {
                    val canonicalRoot = otaDir.canonicalFile.path + File.separator
                    val candidate = File(otaDir, cleanPath).canonicalFile
                    if (candidate.path.startsWith(canonicalRoot) && candidate.isFile) {
                        return WebResourceResponse(
                            mimeType,
                            encoding,
                            200,
                            "OK",
                            headers,
                            FileInputStream(candidate),
                        )
                    }
                } catch (error: Exception) {
                    Log.w(TAG, "Error serving OTA file '$cleanPath': ${error.message}")
                }
            }

            // 2. Fall back to built-in APK assets/mobile_web/
            return try {
                val inputStream = assets.open("$BUILTIN_ASSETS_PREFIX/$cleanPath")
                WebResourceResponse(
                    mimeType,
                    encoding,
                    200,
                    "OK",
                    headers,
                    inputStream,
                )
            } catch (_: Exception) {
                null
            }
        }

        private fun sanitizeRequestedPath(rawPath: String): String? {
            val withoutQuery = rawPath.substringBefore('?').substringBefore('#')
            val trimmed = withoutQuery.trimStart('/').ifEmpty { "index.html" }
            if (trimmed.contains('\u0000') || trimmed.contains('\\')) return null
            val segments = trimmed.split('/')
            for (seg in segments) {
                if (seg.isEmpty() || seg == "." || seg == "..") return null
            }
            return trimmed
        }

        private fun guessMimeType(path: String): String {
            val ext = path.substringAfterLast('.', "").lowercase(Locale.ROOT)
            return when (ext) {
                "html", "htm" -> "text/html"
                "css" -> "text/css"
                "js", "mjs" -> "application/javascript"
                "json" -> "application/json"
                "svg" -> "image/svg+xml"
                "png" -> "image/png"
                "jpg", "jpeg" -> "image/jpeg"
                "webp" -> "image/webp"
                "gif" -> "image/gif"
                "ico" -> "image/x-icon"
                "woff2" -> "font/woff2"
                "woff" -> "font/woff"
                "ttf" -> "font/ttf"
                "txt" -> "text/plain"
                else -> "application/octet-stream"
            }
        }

        private fun isTextMime(mimeType: String): Boolean =
            mimeType.startsWith("text/") ||
                mimeType == "application/javascript" ||
                mimeType == "application/json" ||
                mimeType == "image/svg+xml"
    }

    companion object {
        private const val TAG = "AgentMailActivity"
        private const val JS_INTERFACE_NAME = "AgentMailNative"
        private const val APP_ASSETS_HOST = "appassets.androidplatform.net"
        private const val BUNDLE_PATH_PREFIX = "/bundle/"
        private const val BUNDLE_ENTRY_URL = "https://$APP_ASSETS_HOST${BUNDLE_PATH_PREFIX}index.html"
        private const val BUILTIN_ASSETS_PREFIX = "mobile_web"
        private const val WATCHDOG_TIMEOUT_MS = 5_000L

        private val COLOR_BG_LIGHT = Color.parseColor("#f5f6fa")
        private val COLOR_BG_DARK = Color.parseColor("#0c0f15")
    }
}
