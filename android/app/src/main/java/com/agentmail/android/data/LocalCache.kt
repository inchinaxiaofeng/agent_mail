package com.agentmail.android.data

import android.content.Context
import java.io.File
import java.nio.charset.StandardCharsets
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json

/**
 * File-based SHA blob cache and offline [SyncSnapshot] store under `context.filesDir/mail_cache/`.
 *
 * Layout:
 * - `blobs/<sha>`: UTF-8 content of fetched GitHub blobs (content-addressed by Git blob SHA).
 * - `tree_index.json`: `Map<String, String>` mapping repository relative path to blob SHA.
 * - `snapshot.json`: Last materialized [SyncSnapshot] for instant offline app startup.
 */
class LocalCache(
    private val rootDir: File,
) {
    constructor(context: Context) : this(File(context.applicationContext.filesDir, CACHE_DIR_NAME))

    private val blobsDir: File = File(rootDir, "blobs")
    private val treeIndexFile: File = File(rootDir, "tree_index.json")
    private val snapshotFile: File = File(rootDir, "snapshot.json")
    private val ioLock = Any()

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
    }

    fun hasBlob(sha: String): Boolean {
        val safeSha = sanitizeSha(sha) ?: return false
        return File(blobsDir, safeSha).isFile
    }

    fun getBlob(sha: String): String? {
        val safeSha = sanitizeSha(sha) ?: return null
        val file = File(blobsDir, safeSha)
        if (!file.isFile) return null
        return runCatching { file.readText(StandardCharsets.UTF_8) }.getOrNull()
    }

    fun putBlob(sha: String, content: String) {
        val safeSha = sanitizeSha(sha) ?: return
        synchronized(ioLock) {
            blobsDir.mkdirs()
            atomicWriteText(File(blobsDir, safeSha), content)
        }
    }

    fun getTreeIndex(): Map<String, String> = synchronized(ioLock) {
        if (!treeIndexFile.isFile) return emptyMap()
        runCatching {
            json.decodeFromString<Map<String, String>>(treeIndexFile.readText(StandardCharsets.UTF_8))
        }.getOrDefault(emptyMap())
    }

    fun saveTreeIndex(pathToSha: Map<String, String>) {
        synchronized(ioLock) {
            rootDir.mkdirs()
            atomicWriteText(treeIndexFile, json.encodeToString(pathToSha))
        }
    }

    /**
     * Deletes cached blob files not present in [activeShas] to keep on-device storage compact.
     */
    fun pruneUnusedBlobs(activeShas: Set<String>) {
        synchronized(ioLock) {
            val files = blobsDir.listFiles() ?: return
            for (file in files) {
                if (file.isFile && file.name !in activeShas && !file.name.endsWith(".tmp")) {
                    file.delete()
                }
            }
        }
    }

    fun loadSnapshot(): SyncSnapshot? = synchronized(ioLock) {
        if (!snapshotFile.isFile) return null
        runCatching {
            json.decodeFromString<SyncSnapshot>(snapshotFile.readText(StandardCharsets.UTF_8))
        }.getOrNull()
    }

    fun saveSnapshot(snapshot: SyncSnapshot) {
        synchronized(ioLock) {
            rootDir.mkdirs()
            atomicWriteText(snapshotFile, json.encodeToString(snapshot))
        }
    }

    fun clear() {
        synchronized(ioLock) {
            if (rootDir.exists()) {
                rootDir.deleteRecursively()
            }
        }
    }

    private fun sanitizeSha(sha: String): String? {
        val trimmed = sha.trim()
        if (trimmed.isEmpty() || trimmed.contains('/') || trimmed.contains('\\') || trimmed.contains("..")) {
            return null
        }
        return trimmed
    }

    private fun atomicWriteText(target: File, content: String) {
        target.parentFile?.mkdirs()
        val tmp = File(target.parentFile, ".${target.name}.${System.nanoTime()}.tmp")
        try {
            tmp.writeText(content, StandardCharsets.UTF_8)
            if (!tmp.renameTo(target)) {
                // Fallback copy if atomic rename fails across unusual filesystems
                target.writeText(content, StandardCharsets.UTF_8)
                tmp.delete()
            }
        } catch (t: Throwable) {
            tmp.delete()
            throw t
        }
    }

    companion object {
        private const val CACHE_DIR_NAME = "mail_cache"
    }
}
