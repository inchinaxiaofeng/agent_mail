package com.agentmail.android.ota

import android.content.Context
import com.agentmail.android.data.AppSettings
import com.agentmail.android.data.GitHubApiClient
import com.agentmail.android.data.GitHubApiException
import com.agentmail.android.data.GitHubAuthException
import com.agentmail.android.data.GitHubNotFoundException
import com.agentmail.android.data.GitTreeEntry
import com.agentmail.android.data.utcNowIso
import java.io.File
import java.io.IOException
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.time.Instant
import java.util.Base64
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.OkHttpClient
import okhttp3.Request

@Serializable
data class OtaState(
    val activeSha: String = "",
    val previousSha: String = "",
    val version: String = "",
    val updatedAt: String = "",
    val lastCheckedAt: String = "",
    val failedShas: List<String> = emptyList(),
)

@Serializable
data class OtaStatus(
    val bundleSource: String,
    val bundleSha: String,
    val bundleVersion: String,
    val previousSha: String,
    val updatedAt: String,
    val lastCheckedAt: String,
    val hasOtaInstalled: Boolean,
    val failedShas: List<String> = emptyList(),
)

@Serializable
data class OtaCheckResult(
    val updated: Boolean,
    val skippedReason: String = "",
    val remoteSha: String = "",
    val installedSha: String = "",
    val previousSha: String = "",
    val fileCount: Int = 0,
    val bundleVersion: String = "",
    val status: OtaStatus,
)

/**
 * Manages Over-The-Air (OTA) WebView UI bundles fetched directly from a GitHub repository subtree
 * (default `inchinaxiaofeng/agent_mail` branch `main`, path `mobile_web`).
 *
 * Layout under [rootDir]:
 * - `bundles/<treeSha>/...` — immutable validated bundle directories
 * - `staging/<treeSha>_<ts>/...` — temporary staging area before atomic move
 * - `active.json` — atomically written pointer & rollback metadata
 */
class OtaBundleManager(
    private val rootDir: File,
    private val httpClient: OkHttpClient = GitHubApiClient.defaultHttpClient(),
    private val clock: () -> Instant = { Instant.now() },
) {
    constructor(
        context: Context,
        httpClient: OkHttpClient = GitHubApiClient.defaultHttpClient(),
        clock: () -> Instant = { Instant.now() },
    ) : this(
        rootDir = File(context.applicationContext.filesDir, "ota"),
        httpClient = httpClient,
        clock = clock,
    )

    private val bundlesDir: File get() = File(rootDir, "bundles")
    private val stagingRootDir: File get() = File(rootDir, "staging")
    private val activeStateFile: File get() = File(rootDir, "active.json")

    private val stateLock = Any()
    private val updateMutex = Mutex()

    private val json = Json {
        ignoreUnknownKeys = true
        prettyPrint = true
        encodeDefaults = true
    }

    /**
     * Returns the currently active OTA bundle directory if one is installed, valid, and not
     * blacklisted in `failedShas`; returns `null` when the app should load the built-in APK bundle.
     */
    fun getActiveBundleDir(): File? = synchronized(stateLock) {
        val state = readStateUnlocked()
        resolveValidBundleDir(state.activeSha, state.failedShas)
    }

    /** Returns the current OTA status snapshot for display in Settings and diagnostics. */
    fun getStatus(): OtaStatus = synchronized(stateLock) {
        buildStatusUnlocked(readStateUnlocked())
    }

    /**
     * Checks the configured GitHub repository subtree for a newer `mobile_web` bundle, downloads
     * and validates all files in a staging directory, and atomically activates the new bundle.
     */
    suspend fun checkAndDownloadUpdate(
        settings: AppSettings,
        apply: Boolean = true,
        allowFailedSha: Boolean = false,
    ): OtaCheckResult = updateMutex.withLock {
        withContext(Dispatchers.IO) {
            val owner = settings.otaOwner.trim().ifBlank { AppSettings.DEFAULT_OTA_OWNER }
            val repo = settings.otaRepo.trim().ifBlank { AppSettings.DEFAULT_OTA_REPO }
            val branch = settings.otaBranch.trim().ifBlank { AppSettings.DEFAULT_OTA_BRANCH }
            val pathPrefix = settings.otaPathPrefix.trim().trim('/')
                .ifBlank { AppSettings.DEFAULT_OTA_PATH_PREFIX }
            val apiBase = settings.apiBaseUrl.trim().trimEnd('/')
                .ifBlank { AppSettings.DEFAULT_API_BASE_URL }
            val fallbackToken = settings.token.trim().takeIf { it.isNotEmpty() }

            val nowIso = utcNowIso(clock())

            // 1. Resolve subtree SHA from branch root tree (no auth needed for public repos;
            //    falls back to Bearer token on 401/403/404 when configured).
            val (remoteTreeSha, useAuth) = resolveSubtreeSha(
                apiBase = apiBase,
                owner = owner,
                repo = repo,
                branch = branch,
                pathPrefix = pathPrefix,
                fallbackToken = fallbackToken,
            )

            validateTreeSha(remoteTreeSha)

            // 2. Record lastCheckedAt and short-circuit if already active or blacklisted.
            val currentState = synchronized(stateLock) {
                val updated = readStateUnlocked().copy(lastCheckedAt = nowIso)
                writeStateUnlocked(updated)
                updated
            }

            if (remoteTreeSha == currentState.activeSha &&
                isValidBundleDir(File(bundlesDir, remoteTreeSha))
            ) {
                val status = getStatus()
                return@withContext OtaCheckResult(
                    updated = false,
                    skippedReason = "already_up_to_date",
                    remoteSha = remoteTreeSha,
                    installedSha = currentState.activeSha,
                    previousSha = currentState.previousSha,
                    bundleVersion = status.bundleVersion,
                    status = status,
                )
            }

            if (!allowFailedSha && remoteTreeSha in currentState.failedShas) {
                val status = getStatus()
                return@withContext OtaCheckResult(
                    updated = false,
                    skippedReason = "failed_sha",
                    remoteSha = remoteTreeSha,
                    installedSha = currentState.activeSha,
                    previousSha = currentState.previousSha,
                    bundleVersion = status.bundleVersion,
                    status = status,
                )
            }

            // 3. Fetch recursive tree for the target subtree.
            val tokenToUse = if (useAuth) fallbackToken else null
            val subtreeUrl =
                "$apiBase/repos/${encodeSegment(owner)}/${encodeSegment(repo)}/git/trees/${encodeSegment(remoteTreeSha)}?recursive=1"
            val (subtreeBody, effectiveAuth) = executeGetWithOptionalAuthFallback(
                url = subtreeUrl,
                initialToken = tokenToUse,
                fallbackToken = fallbackToken,
            )
            val subtreeDto = json.decodeFromString<GitTreeResponseDto>(subtreeBody)
            val blobs = subtreeDto.tree.filter { it.type == "blob" && it.sha.isNotBlank() }
            if (blobs.isEmpty()) {
                throw IllegalStateException("OTA subtree '$pathPrefix' ($remoteTreeSha) contains no files")
            }

            // 4. Validate ALL relative paths strictly BEFORE downloading or creating files.
            for (blob in blobs) {
                validateRelativeBundlePath(blob.path)
            }

            val stagingDir = File(stagingRootDir, "${remoteTreeSha}_${clock().toEpochMilli()}")
            stagingDir.mkdirs()
            val stagingCanonicalPrefix = stagingDir.canonicalFile.path + File.separator

            try {
                // 5. Download all blobs into staging with bounded concurrency.
                val blobToken = if (effectiveAuth) fallbackToken else null
                val semaphore = Semaphore(MAX_CONCURRENT_BLOB_FETCHES)
                coroutineScope {
                    blobs.map { entry ->
                        async {
                            semaphore.withPermit {
                                val blobUrl =
                                    "$apiBase/repos/${encodeSegment(owner)}/${encodeSegment(repo)}/git/blobs/${encodeSegment(entry.sha)}"
                                val (blobBody, _) = executeGetWithOptionalAuthFallback(
                                    url = blobUrl,
                                    initialToken = blobToken,
                                    fallbackToken = fallbackToken,
                                )
                                val blobDto = json.decodeFromString<GitBlobResponseDto>(blobBody)
                                val rawBytes = decodeBlobBytes(blobDto.content, blobDto.encoding)

                                val targetFile = File(stagingDir, entry.path)
                                val canonicalPath = targetFile.canonicalFile.path
                                if (!canonicalPath.startsWith(stagingCanonicalPrefix)) {
                                    throw SecurityException("OTA path escaped staging directory: ${entry.path}")
                                }
                                targetFile.parentFile?.mkdirs()
                                targetFile.writeBytes(rawBytes)
                            }
                        }
                    }.awaitAll()
                }

                // 6. Verify required files exist and are non-empty.
                for (required in REQUIRED_BUNDLE_FILES) {
                    val file = File(stagingDir, required)
                    if (!file.isFile || file.length() <= 0L) {
                        throw IllegalStateException("OTA bundle missing required file: $required")
                    }
                }

                val bundleVersion = readBundleVersion(stagingDir).ifBlank { remoteTreeSha.take(7) }

                // 7. Atomically move staging -> bundles/<remoteTreeSha> and update active.json.
                bundlesDir.mkdirs()
                val targetBundleDir = File(bundlesDir, remoteTreeSha)
                val finalState = synchronized(stateLock) {
                    val latest = readStateUnlocked()
                    if (targetBundleDir.exists()) {
                        // Safe to replace unless somehow currently active
                        if (latest.activeSha != remoteTreeSha) {
                            targetBundleDir.deleteRecursively()
                        } else {
                            stagingDir.deleteRecursively()
                        }
                    }
                    if (stagingDir.exists()) {
                        moveDirectoryAtomically(stagingDir, targetBundleDir)
                    }

                    val updatedTime = utcNowIso(clock())
                    if (apply) {
                        val newPrevious = if (
                            latest.activeSha.isNotBlank() &&
                            latest.activeSha != remoteTreeSha &&
                            isValidBundleDir(File(bundlesDir, latest.activeSha))
                        ) {
                            latest.activeSha
                        } else {
                            latest.previousSha.takeIf { it != remoteTreeSha }.orEmpty()
                        }
                        val nextState = latest.copy(
                            activeSha = remoteTreeSha,
                            previousSha = newPrevious,
                            version = bundleVersion,
                            updatedAt = updatedTime,
                            lastCheckedAt = updatedTime,
                            failedShas = latest.failedShas.filterNot { it == remoteTreeSha },
                        )
                        writeStateUnlocked(nextState)
                        pruneOldBundlesUnlocked(setOf(nextState.activeSha, nextState.previousSha))
                        nextState
                    } else {
                        val nextState = latest.copy(lastCheckedAt = updatedTime)
                        writeStateUnlocked(nextState)
                        nextState
                    }
                }

                OtaCheckResult(
                    updated = true,
                    remoteSha = remoteTreeSha,
                    installedSha = remoteTreeSha,
                    previousSha = finalState.previousSha,
                    fileCount = blobs.size,
                    bundleVersion = bundleVersion,
                    status = buildStatusUnlocked(finalState),
                )
            } finally {
                if (stagingDir.exists()) {
                    stagingDir.deleteRecursively()
                }
            }
        }
    }

    /**
     * Rolls back the active OTA bundle to `previousSha` (if valid) or to the built-in APK bundle
     * when [toBuiltin] is true or no valid previous bundle exists.
     */
    fun rollback(toBuiltin: Boolean = false): OtaStatus = synchronized(stateLock) {
        val current = readStateUnlocked()
        val nowIso = utcNowIso(clock())
        val next = if (toBuiltin) {
            current.copy(
                activeSha = "",
                previousSha = "",
                version = "",
                updatedAt = nowIso,
            )
        } else {
            val prevDir = resolveValidBundleDir(current.previousSha, current.failedShas)
            if (prevDir != null) {
                current.copy(
                    activeSha = current.previousSha,
                    previousSha = "",
                    version = readBundleVersion(prevDir).ifBlank { current.previousSha.take(7) },
                    updatedAt = nowIso,
                )
            } else {
                current.copy(
                    activeSha = "",
                    previousSha = "",
                    version = "",
                    updatedAt = nowIso,
                )
            }
        }
        writeStateUnlocked(next)
        pruneOldBundlesUnlocked(setOf(next.activeSha, next.previousSha))
        buildStatusUnlocked(next)
    }

    /**
     * Blacklists [sha] in `failedShas` and automatically falls back to `previousSha` (if valid and
     * not blacklisted) or to the built-in APK bundle.
     */
    fun markCurrentBundleFailed(sha: String): OtaStatus = synchronized(stateLock) {
        val cleanSha = sha.trim()
        val current = readStateUnlocked()
        val nowIso = utcNowIso(clock())
        val updatedFailed = if (cleanSha.isNotEmpty() && cleanSha !in current.failedShas) {
            (current.failedShas + cleanSha).takeLast(MAX_FAILED_SHAS)
        } else {
            current.failedShas
        }

        val next = if (cleanSha.isNotEmpty() && current.activeSha == cleanSha) {
            val prevDir = resolveValidBundleDir(current.previousSha, updatedFailed)
            if (prevDir != null && current.previousSha != cleanSha) {
                current.copy(
                    activeSha = current.previousSha,
                    previousSha = "",
                    version = readBundleVersion(prevDir).ifBlank { current.previousSha.take(7) },
                    updatedAt = nowIso,
                    failedShas = updatedFailed,
                )
            } else {
                current.copy(
                    activeSha = "",
                    previousSha = "",
                    version = "",
                    updatedAt = nowIso,
                    failedShas = updatedFailed,
                )
            }
        } else {
            current.copy(
                failedShas = updatedFailed,
                previousSha = if (current.previousSha == cleanSha) "" else current.previousSha,
            )
        }

        writeStateUnlocked(next)
        pruneOldBundlesUnlocked(setOf(next.activeSha, next.previousSha))
        buildStatusUnlocked(next)
    }

    // ------------------------------------------------------------------
    // Internal helpers
    // ------------------------------------------------------------------

    private fun resolveSubtreeSha(
        apiBase: String,
        owner: String,
        repo: String,
        branch: String,
        pathPrefix: String,
        fallbackToken: String?,
    ): Pair<String, Boolean> {
        val segments = pathPrefix.split('/').filter { it.isNotBlank() }
        require(segments.isNotEmpty()) { "OTA path prefix must be non-empty" }

        var currentRef = encodePath(branch)
        var resolvedSha = ""
        var useAuth = false

        for (segment in segments) {
            val url =
                "$apiBase/repos/${encodeSegment(owner)}/${encodeSegment(repo)}/git/trees/$currentRef"
            val (body, usedAuth) = executeGetWithOptionalAuthFallback(
                url = url,
                initialToken = if (useAuth) fallbackToken else null,
                fallbackToken = fallbackToken,
            )
            useAuth = usedAuth
            val treeDto = json.decodeFromString<GitTreeResponseDto>(body)
            val entry = treeDto.tree.firstOrNull { it.path == segment && it.type == "tree" }
                ?: throw GitHubNotFoundException(
                    "OTA path '$pathPrefix' (segment '$segment') not found in $owner/$repo@$branch",
                )
            if (entry.sha.isBlank()) {
                throw IllegalStateException("OTA tree entry '$segment' has empty SHA")
            }
            resolvedSha = entry.sha
            currentRef = encodeSegment(entry.sha)
        }

        return resolvedSha to useAuth
    }

    private fun executeGetWithOptionalAuthFallback(
        url: String,
        initialToken: String?,
        fallbackToken: String?,
    ): Pair<String, Boolean> {
        val firstRes = executeGet(url, initialToken)
        if (firstRes.code in 200..299) {
            return firstRes.body to (initialToken != null)
        }

        val canRetryWithAuth = initialToken == null &&
            !fallbackToken.isNullOrBlank() &&
            firstRes.code in setOf(401, 403, 404)

        if (canRetryWithAuth) {
            val retryRes = executeGet(url, fallbackToken)
            if (retryRes.code in 200..299) {
                return retryRes.body to true
            }
            throw mapHttpError(retryRes.code, retryRes.body, "OTA GitHub request failed ($url)")
        }

        throw mapHttpError(firstRes.code, firstRes.body, "OTA GitHub request failed ($url)")
    }

    private fun executeGet(url: String, bearerToken: String?): HttpResult {
        val reqBuilder = Request.Builder()
            .url(url)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .header("User-Agent", "AgentMail-Android-OTA/0.2")
            .get()
        if (!bearerToken.isNullOrBlank()) {
            reqBuilder.header("Authorization", "Bearer $bearerToken")
        }
        httpClient.newCall(reqBuilder.build()).execute().use { response ->
            return HttpResult(
                code = response.code,
                body = response.body?.string().orEmpty(),
            )
        }
    }

    private fun decodeBlobBytes(rawContent: String, encoding: String): ByteArray {
        if (encoding.equals("utf-8", ignoreCase = true) || encoding.equals("utf8", ignoreCase = true)) {
            return rawContent.toByteArray(StandardCharsets.UTF_8)
        }
        return Base64.getMimeDecoder().decode(rawContent)
    }

    private fun validateTreeSha(sha: String) {
        if (!SAFE_SHA_REGEX.matches(sha) || sha == "." || sha == "..") {
            throw SecurityException("Invalid OTA tree SHA: $sha")
        }
    }

    private fun validateRelativeBundlePath(path: String) {
        if (path.isBlank() ||
            path.startsWith("/") ||
            path.endsWith("/") ||
            path.contains('\u0000') ||
            path.contains('\\')
        ) {
            throw SecurityException("Invalid OTA bundle path: $path")
        }
        val segments = path.split('/')
        for (segment in segments) {
            if (segment.isEmpty() || segment == "." || segment == "..") {
                throw SecurityException("Path traversal rejected in OTA bundle: $path")
            }
        }
    }

    private fun resolveValidBundleDir(sha: String, failedShas: List<String>): File? {
        val clean = sha.trim()
        if (clean.isEmpty() || clean in failedShas) return null
        if (!SAFE_SHA_REGEX.matches(clean) || clean == "." || clean == "..") return null
        val dir = File(bundlesDir, clean)
        return if (isValidBundleDir(dir)) dir else null
    }

    private fun isValidBundleDir(dir: File): Boolean {
        if (!dir.isDirectory) return false
        val indexFile = File(dir, "index.html")
        return indexFile.isFile && indexFile.length() > 0L
    }

    private fun readBundleVersion(dir: File): String {
        val manifest = File(dir, "manifest.json")
        if (!manifest.isFile) return ""
        return runCatching {
            val obj = json.decodeFromString<JsonObject>(manifest.readText(StandardCharsets.UTF_8))
            obj["version"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        }.getOrDefault("")
    }

    private fun buildStatusUnlocked(state: OtaState): OtaStatus {
        val activeDir = resolveValidBundleDir(state.activeSha, state.failedShas)
        val hasOta = activeDir != null
        val version = if (hasOta) {
            state.version.ifBlank { readBundleVersion(activeDir!!).ifBlank { state.activeSha.take(7) } }
        } else {
            "builtin"
        }
        return OtaStatus(
            bundleSource = if (hasOta) SOURCE_OTA else SOURCE_BUILTIN,
            bundleSha = if (hasOta) state.activeSha else "",
            bundleVersion = version,
            previousSha = state.previousSha,
            updatedAt = state.updatedAt,
            lastCheckedAt = state.lastCheckedAt,
            hasOtaInstalled = hasOta,
            failedShas = state.failedShas,
        )
    }

    private fun readStateUnlocked(): OtaState {
        if (!activeStateFile.isFile) return OtaState()
        return runCatching {
            json.decodeFromString<OtaState>(activeStateFile.readText(StandardCharsets.UTF_8))
        }.getOrDefault(OtaState())
    }

    private fun writeStateUnlocked(state: OtaState) {
        rootDir.mkdirs()
        val tmpFile = File(rootDir, "active.json.tmp")
        tmpFile.writeText(json.encodeToString(state) + "\n", StandardCharsets.UTF_8)
        moveFileAtomically(tmpFile, activeStateFile)
    }

    private fun pruneOldBundlesUnlocked(keepShas: Set<String>) {
        val keep = keepShas.filter { it.isNotBlank() }.toSet()
        bundlesDir.listFiles()?.forEach { child ->
            if (child.isDirectory && child.name !in keep) {
                child.deleteRecursively()
            }
        }
    }

    private fun moveFileAtomically(source: File, target: File) {
        try {
            Files.move(
                source.toPath(),
                target.toPath(),
                StandardCopyOption.REPLACE_EXISTING,
                StandardCopyOption.ATOMIC_MOVE,
            )
        } catch (_: AtomicMoveNotSupportedException) {
            Files.move(
                source.toPath(),
                target.toPath(),
                StandardCopyOption.REPLACE_EXISTING,
            )
        } catch (_: IOException) {
            if (target.exists()) target.delete()
            if (!source.renameTo(target)) {
                source.copyTo(target, overwrite = true)
                source.delete()
            }
        }
    }

    private fun moveDirectoryAtomically(source: File, target: File) {
        try {
            Files.move(
                source.toPath(),
                target.toPath(),
                StandardCopyOption.ATOMIC_MOVE,
            )
        } catch (_: AtomicMoveNotSupportedException) {
            Files.move(source.toPath(), target.toPath())
        }
    }

    private fun encodeSegment(segment: String): String =
        URLEncoder.encode(segment, StandardCharsets.UTF_8.name()).replace("+", "%20")

    private fun encodePath(path: String): String =
        path.trimStart('/').split('/').joinToString("/") { encodeSegment(it) }

    private fun extractApiMessage(body: String): String? {
        if (body.isBlank()) return null
        return runCatching {
            val obj = json.decodeFromString<JsonObject>(body)
            obj["message"]?.jsonPrimitive?.contentOrNull
        }.getOrNull()
    }

    private fun mapHttpError(code: Int, body: String, fallbackPrefix: String): GitHubApiException {
        val apiMessage = extractApiMessage(body)
        val detail = if (!apiMessage.isNullOrBlank()) "$fallbackPrefix: $apiMessage" else "$fallbackPrefix (HTTP $code)"
        return when (code) {
            401, 403 -> GitHubAuthException(code, detail, body)
            404 -> GitHubNotFoundException(detail, body)
            else -> GitHubApiException(code, detail, body)
        }
    }

    private data class HttpResult(
        val code: Int,
        val body: String,
    )

    @Serializable
    private data class GitTreeResponseDto(
        val sha: String = "",
        val truncated: Boolean = false,
        val tree: List<GitTreeEntry> = emptyList(),
    )

    @Serializable
    private data class GitBlobResponseDto(
        val sha: String = "",
        val content: String = "",
        val encoding: String = "base64",
    )

    companion object {
        const val SOURCE_OTA = "ota"
        const val SOURCE_BUILTIN = "builtin"

        private const val MAX_CONCURRENT_BLOB_FETCHES = 6
        private const val MAX_FAILED_SHAS = 25
        private val SAFE_SHA_REGEX = Regex("^[A-Za-z0-9._-]{4,128}$")
        private val REQUIRED_BUNDLE_FILES = listOf("index.html", "app.css", "app.js")
    }
}
