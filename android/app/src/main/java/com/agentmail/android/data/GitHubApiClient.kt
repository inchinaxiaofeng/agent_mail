package com.agentmail.android.data

import java.io.IOException
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.util.Base64
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody

open class GitHubApiException(
    val statusCode: Int,
    message: String,
    val responseBody: String? = null,
) : IOException(message)

class GitHubAuthException(
    statusCode: Int,
    message: String,
    responseBody: String? = null,
) : GitHubApiException(statusCode, message, responseBody)

class GitHubNotFoundException(
    message: String,
    responseBody: String? = null,
) : GitHubApiException(404, message, responseBody)

class GitHubConflictException(
    message: String,
    responseBody: String? = null,
) : GitHubApiException(409, message, responseBody)

@Serializable
data class GitTreeEntry(
    val path: String = "",
    val mode: String = "",
    val type: String = "",
    val sha: String = "",
    val size: Long = 0L,
)

sealed class TreeFetchResult {
    data object NotModified : TreeFetchResult()
    data object EmptyRepository : TreeFetchResult()
    data class Updated(
        val treeSha: String,
        val etag: String?,
        val entries: List<GitTreeEntry>,
        val truncated: Boolean,
    ) : TreeFetchResult()
}

data class FileContentResult(
    val path: String,
    val sha: String,
    val content: String,
)

data class PutFileResult(
    val path: String,
    val contentSha: String,
    val commitSha: String,
)

/**
 * OkHttp-based GitHub REST API v3 client supporting configurable `apiBaseUrl` (default
 * `https://api.github.com`) for syncing Agent Mail repositories directly over HTTPS.
 */
class GitHubApiClient(
    private val httpClient: OkHttpClient = defaultHttpClient(),
) {
    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = false
    }

    suspend fun authenticatedLogin(settings: AppSettings): String = withContext(Dispatchers.IO) {
        validateRepoSettings(settings)
        val request = buildRequest(baseUrl(settings)+"/user", settings).get().build()
        httpClient.newCall(request).execute().use { response ->
            require(response.isSuccessful)
            json.decodeFromString<JsonObject>(response.body!!.string()).getValue("login").jsonPrimitive.content.lowercase()
        }
    }

    /**
     * Verifies repository access and returns default branch and permission summary.
     */
    suspend fun testConnection(settings: AppSettings): RepoConnectionInfo = withContext(Dispatchers.IO) {
        validateRepoSettings(settings)
        val url = "${baseUrl(settings)}/repos/${encodeSegment(settings.owner)}/${encodeSegment(settings.repo)}"
        val request = buildRequest(url, settings).get().build()

        httpClient.newCall(request).execute().use { response ->
            val body = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw mapHttpError(response.code, body, "Failed to access repository ${settings.repoFullName}")
            }
            val dto = json.decodeFromString<RepoResponseDto>(body)
            RepoConnectionInfo(
                repositoryId = dto.id,
                fullName = dto.fullName.ifBlank { settings.repoFullName },
                defaultBranch = dto.defaultBranch.ifBlank { AppSettings.DEFAULT_BRANCH },
                isPrivate = dto.isPrivate && (dto.visibility == null || dto.visibility == "private"),
                canPush = dto.permissions?.push ?: false,
                canPull = dto.permissions?.pull ?: true,
                description = dto.description.orEmpty(),
            )
        }
    }

    /**
     * Fetches the recursive Git tree for `settings.branch`, supporting conditional ETag `304`.
     */
    suspend fun fetchTree(
        settings: AppSettings,
        etag: String? = null,
    ): TreeFetchResult = withContext(Dispatchers.IO) {
        validateRepoSettings(settings)
        val branchEncoded = encodePath(settings.branch.ifBlank { AppSettings.DEFAULT_BRANCH })
        val url = "${baseUrl(settings)}/repos/${encodeSegment(settings.owner)}/${encodeSegment(settings.repo)}/git/trees/$branchEncoded?recursive=1"
        val reqBuilder = buildRequest(url, settings).get()
        if (!etag.isNullOrBlank()) {
            reqBuilder.header("If-None-Match", etag)
        }

        httpClient.newCall(reqBuilder.build()).execute().use { response ->
            if (response.code == 304) {
                return@withContext TreeFetchResult.NotModified
            }
            val body = response.body?.string().orEmpty()
            if (response.code == 404 || response.code == 409) {
                // Empty repository or unborn branch returns 409 ("Git Repository is empty") or 404
                return@withContext TreeFetchResult.EmptyRepository
            }
            if (!response.isSuccessful) {
                throw mapHttpError(response.code, body, "Failed to fetch repository tree")
            }

            val dto = json.decodeFromString<GitTreeResponseDto>(body)
            TreeFetchResult.Updated(
                treeSha = dto.sha,
                etag = response.header("ETag"),
                entries = dto.tree,
                truncated = dto.truncated,
            )
        }
    }

    /**
     * Fetches a Git blob by SHA and decodes its UTF-8 content (supports files > 1 MB).
     */
    suspend fun fetchBlob(
        settings: AppSettings,
        sha: String,
    ): String = withContext(Dispatchers.IO) {
        validateRepoSettings(settings)
        val url = "${baseUrl(settings)}/repos/${encodeSegment(settings.owner)}/${encodeSegment(settings.repo)}/git/blobs/${encodeSegment(sha)}"
        val request = buildRequest(url, settings).get().build()

        httpClient.newCall(request).execute().use { response ->
            val body = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw mapHttpError(response.code, body, "Failed to fetch blob $sha")
            }
            val dto = json.decodeFromString<GitBlobResponseDto>(body)
            decodeGitHubContent(dto.content, dto.encoding)
        }
    }

    /**
     * Reads a file's latest SHA and decoded UTF-8 content via the GitHub Contents API.
     * Returns `null` if the file does not exist (`404`).
     */
    suspend fun getFileShaAndContent(
        settings: AppSettings,
        path: String,
    ): FileContentResult? = withContext(Dispatchers.IO) {
        validateRepoSettings(settings)
        val branch = encodeQueryParam(settings.branch.ifBlank { AppSettings.DEFAULT_BRANCH })
        val url = "${baseUrl(settings)}/repos/${encodeSegment(settings.owner)}/${encodeSegment(settings.repo)}/contents/${encodePath(path)}?ref=$branch"
        val request = buildRequest(url, settings).get().build()

        httpClient.newCall(request).execute().use { response ->
            if (response.code == 404) {
                return@withContext null
            }
            val body = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw mapHttpError(response.code, body, "Failed to read file $path")
            }
            val dto = json.decodeFromString<ContentsResponseDto>(body)
            val decoded = if (!dto.content.isNullOrEmpty()) {
                decodeGitHubContent(dto.content, dto.encoding)
            } else if (dto.sha.isNotBlank()) {
                fetchBlob(settings, dto.sha)
            } else {
                ""
            }
            FileContentResult(
                path = dto.path.ifBlank { path },
                sha = dto.sha,
                content = decoded,
            )
        }
    }

    /**
     * Creates or updates a file via `PUT /repos/{owner}/{repo}/contents/{path}`.
     *
     * Throws [GitHubConflictException] on HTTP `409` (or `422` SHA mismatch) so callers such as
     * cursor updates can re-read and retry cleanly.
     */
    suspend fun putFile(
        settings: AppSettings,
        path: String,
        contentUtf8: String,
        commitMessage: String,
        existingSha: String? = null,
    ): PutFileResult = withContext(Dispatchers.IO) {
        validateRepoSettings(settings)
        val url = "${baseUrl(settings)}/repos/${encodeSegment(settings.owner)}/${encodeSegment(settings.repo)}/contents/${encodePath(path)}"
        val encodedContent = Base64.getEncoder().encodeToString(contentUtf8.toByteArray(StandardCharsets.UTF_8))
        val payload = PutFileRequestDto(
            message = commitMessage,
            content = encodedContent,
            branch = settings.branch.ifBlank { AppSettings.DEFAULT_BRANCH },
            sha = existingSha?.takeIf { it.isNotBlank() },
        )
        val requestBody = json.encodeToString(payload).toRequestBody(JSON_MEDIA_TYPE)
        val request = buildRequest(url, settings).put(requestBody).build()

        httpClient.newCall(request).execute().use { response ->
            val body = response.body?.string().orEmpty()
            if (response.code == 409) {
                throw GitHubConflictException(
                    "Conflict updating $path: ${extractApiMessage(body) ?: "SHA mismatch (409)"}",
                    body,
                )
            }
            if (response.code == 422 && body.contains("sha", ignoreCase = true)) {
                throw GitHubConflictException(
                    "Conflict updating $path: ${extractApiMessage(body) ?: "Missing or stale SHA (422)"}",
                    body,
                )
            }
            if (!response.isSuccessful) {
                throw mapHttpError(response.code, body, "Failed to write file $path")
            }
            val dto = json.decodeFromString<PutFileResponseDto>(body)
            PutFileResult(
                path = dto.content?.path?.ifBlank { path } ?: path,
                contentSha = dto.content?.sha.orEmpty(),
                commitSha = dto.commit?.sha.orEmpty(),
            )
        }
    }

    private fun validateRepoSettings(settings: AppSettings) {
        require(settings.owner.isNotBlank()) { "GitHub repository owner is required" }
        require(settings.repo.isNotBlank()) { "GitHub repository name is required" }
    }

    private fun baseUrl(settings: AppSettings): String =
        settings.apiBaseUrl.trim().trimEnd('/').ifBlank { AppSettings.DEFAULT_API_BASE_URL }

    private fun buildRequest(url: String, settings: AppSettings): Request.Builder {
        val builder = Request.Builder()
            .url(url)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .header("User-Agent", "AgentMail-Android/0.1")
        if (settings.token.isNotBlank()) {
            builder.header("Authorization", "Bearer ${settings.token.trim()}")
        }
        return builder
    }

    private fun decodeGitHubContent(rawContent: String, encoding: String): String {
        if (encoding.equals("utf-8", ignoreCase = true) || encoding.equals("utf8", ignoreCase = true)) {
            return rawContent
        }
        val bytes = Base64.getMimeDecoder().decode(rawContent)
        return String(bytes, StandardCharsets.UTF_8)
    }

    private fun encodeSegment(segment: String): String =
        URLEncoder.encode(segment, StandardCharsets.UTF_8.name()).replace("+", "%20")

    private fun encodeQueryParam(value: String): String =
        URLEncoder.encode(value, StandardCharsets.UTF_8.name())

    private fun encodePath(path: String): String =
        path.trimStart('/').split('/').joinToString("/") { encodeSegment(it) }

    private fun extractApiMessage(body: String): String? {
        if (body.isBlank()) return null
        return runCatching {
            val obj = json.decodeFromString<JsonObject>(body)
            obj["message"]?.jsonPrimitive?.content
        }.getOrNull()
    }

    private fun mapHttpError(code: Int, body: String, fallbackPrefix: String): GitHubApiException {
        val apiMessage = extractApiMessage(body)
        val detail = if (!apiMessage.isNullOrBlank()) "$fallbackPrefix: $apiMessage" else "$fallbackPrefix (HTTP $code)"
        return when (code) {
            401 -> GitHubAuthException(
                code,
                "Authentication failed (401): ${apiMessage ?: "Invalid or expired GitHub token"}",
                body,
            )
            403 -> GitHubAuthException(
                code,
                "Access forbidden or rate-limited (403): ${apiMessage ?: "Verify token repo scope"}",
                body,
            )
            404 -> GitHubNotFoundException(detail, body)
            409 -> GitHubConflictException(detail, body)
            else -> GitHubApiException(code, detail, body)
        }
    }

    @Serializable
    private data class RepoPermissionsDto(
        val pull: Boolean = true,
        val push: Boolean = false,
        val admin: Boolean = false,
    )

    @Serializable
    private data class RepoResponseDto(
        val id: Long = 0,
        @SerialName("full_name") val fullName: String = "",
        @SerialName("default_branch") val defaultBranch: String = "main",
        @SerialName("private") val isPrivate: Boolean = false,
        val visibility: String? = null,
        val description: String? = null,
        val permissions: RepoPermissionsDto? = null,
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

    @Serializable
    private data class ContentsResponseDto(
        val path: String = "",
        val sha: String = "",
        val content: String? = null,
        val encoding: String = "base64",
    )

    @Serializable
    private data class PutFileRequestDto(
        val message: String,
        val content: String,
        val branch: String,
        val sha: String? = null,
    )

    @Serializable
    private data class PutFileContentMetaDto(
        val path: String = "",
        val sha: String = "",
    )

    @Serializable
    private data class PutFileCommitMetaDto(
        val sha: String = "",
    )

    @Serializable
    private data class PutFileResponseDto(
        val content: PutFileContentMetaDto? = null,
        val commit: PutFileCommitMetaDto? = null,
    )

    companion object {
        private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()

        fun defaultHttpClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(30, TimeUnit.SECONDS)
            .writeTimeout(30, TimeUnit.SECONDS)
            .build()
    }
}
