package com.agentmail.android.ota

import com.agentmail.android.data.AppSettings
import java.io.File
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.time.Instant
import java.util.Base64
import kotlinx.coroutines.test.runTest
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test

class OtaBundleManagerTest {

    private lateinit var server: MockWebServer
    private lateinit var tempDir: File
    private lateinit var manager: OtaBundleManager
    private var currentInstant = Instant.parse("2026-12-16T06:00:00.000Z")

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        tempDir = Files.createTempDirectory("agent_mail_ota_test").toFile()
        manager = OtaBundleManager(
            rootDir = tempDir,
            clock = { currentInstant },
        )
    }

    @After
    fun tearDown() {
        server.shutdown()
        tempDir.deleteRecursively()
    }

    private fun testSettings(token: String = ""): AppSettings = AppSettings(
        owner = "acme",
        repo = "mail_data",
        token = token,
        apiBaseUrl = server.url("/").toString().trimEnd('/'),
        otaOwner = "inchinaxiaofeng",
        otaRepo = "agent_mail",
        otaBranch = "main",
        otaPathPrefix = "mobile_web",
        otaAutoCheck = true,
    )

    @Test
    fun checkDownloadActivateAndSkipWhenSameTreeSha() = runTest {
        val v1TreeSha = "1111111111111111111111111111111111111111"
        val fetchedBlobs = java.util.concurrent.CopyOnWriteArrayList<String>()

        val blobs = mapOf(
            "blob-index-v1" to "<!doctype html><html><body>v1</body></html>",
            "blob-css-v1" to "body { color: #111; }",
            "blob-js-v1" to "console.log('v1');",
            "blob-manifest-v1" to """{"version":"1.0.0"}""",
        )

        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                return when (path) {
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/main" -> {
                        // Public repo check must NOT require auth header
                        assertNull(request.getHeader("Authorization"))
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "root-sha-1",
                              "truncated": false,
                              "tree": [
                                {"path": "README.md", "mode": "100644", "type": "blob", "sha": "readme-sha"},
                                {"path": "mobile_web", "mode": "040000", "type": "tree", "sha": "$v1TreeSha"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/$v1TreeSha?recursive=1" -> {
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "$v1TreeSha",
                              "truncated": false,
                              "tree": [
                                {"path": "index.html", "mode": "100644", "type": "blob", "sha": "blob-index-v1"},
                                {"path": "app.css", "mode": "100644", "type": "blob", "sha": "blob-css-v1"},
                                {"path": "app.js", "mode": "100644", "type": "blob", "sha": "blob-js-v1"},
                                {"path": "manifest.json", "mode": "100644", "type": "blob", "sha": "blob-manifest-v1"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    else -> {
                        val sha = path.substringAfterLast('/')
                        val content = blobs[sha] ?: return MockResponse().setResponseCode(404)
                        fetchedBlobs.add(sha)
                        blobResponse(sha, content)
                    }
                }
            }
        }

        // Initially builtin
        assertNull(manager.getActiveBundleDir())
        assertEquals(OtaBundleManager.SOURCE_BUILTIN, manager.getStatus().bundleSource)
        assertFalse(manager.getStatus().hasOtaInstalled)

        // 1. First check downloads and activates v1
        val res1 = manager.checkAndDownloadUpdate(testSettings())
        assertTrue(res1.updated)
        assertEquals(v1TreeSha, res1.installedSha)
        assertEquals(4, res1.fileCount)
        assertEquals("1.0.0", res1.bundleVersion)
        assertEquals(4, fetchedBlobs.size)

        val activeDir = manager.getActiveBundleDir()
        assertNotNull(activeDir)
        assertTrue(File(activeDir!!, "index.html").readText().contains("v1"))
        assertTrue(File(activeDir, "app.css").isFile)
        assertTrue(File(activeDir, "app.js").isFile)

        val status = manager.getStatus()
        assertEquals(OtaBundleManager.SOURCE_OTA, status.bundleSource)
        assertEquals(v1TreeSha, status.bundleSha)
        assertEquals("1.0.0", status.bundleVersion)
        assertTrue(status.hasOtaInstalled)
        assertEquals("2026-12-16T06:00:00.000Z", status.lastCheckedAt)

        // 2. Re-checking with same treeSha skips blob downloads completely
        fetchedBlobs.clear()
        currentInstant = Instant.parse("2026-12-16T06:05:00.000Z")
        val res2 = manager.checkAndDownloadUpdate(testSettings())
        assertFalse(res2.updated)
        assertTrue("Expected zero redundant blob downloads", fetchedBlobs.isEmpty())
        assertEquals("2026-12-16T06:05:00.000Z", manager.getStatus().lastCheckedAt)
    }

    @Test
    fun rejectsPathTraversalWithoutTouchingActiveBundle() = runTest {
        val v1TreeSha = "1111111111111111111111111111111111111111"
        val evilTreeSha = "badbadbadbadbadbadbadbadbadbadbadbadbadb"
        var serveEvil = false

        val blobs = mapOf(
            "b-idx" to "<html>v1</html>",
            "b-css" to "body{}",
            "b-js" to "window.v=1;",
            "b-man" to """{"version":"1.0.0"}""",
            "b-evil" to "alert('pwned');",
        )

        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                return when (path) {
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/main" -> {
                        val targetSha = if (serveEvil) evilTreeSha else v1TreeSha
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "root",
                              "tree": [
                                {"path": "mobile_web", "mode": "040000", "type": "tree", "sha": "$targetSha"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/$v1TreeSha?recursive=1" -> {
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "$v1TreeSha",
                              "tree": [
                                {"path": "index.html", "mode": "100644", "type": "blob", "sha": "b-idx"},
                                {"path": "app.css", "mode": "100644", "type": "blob", "sha": "b-css"},
                                {"path": "app.js", "mode": "100644", "type": "blob", "sha": "b-js"},
                                {"path": "manifest.json", "mode": "100644", "type": "blob", "sha": "b-man"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/$evilTreeSha?recursive=1" -> {
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "$evilTreeSha",
                              "tree": [
                                {"path": "index.html", "mode": "100644", "type": "blob", "sha": "b-idx"},
                                {"path": "app.css", "mode": "100644", "type": "blob", "sha": "b-css"},
                                {"path": "app.js", "mode": "100644", "type": "blob", "sha": "b-js"},
                                {"path": "../evil.js", "mode": "100644", "type": "blob", "sha": "b-evil"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    else -> {
                        val sha = path.substringAfterLast('/')
                        val content = blobs[sha] ?: return MockResponse().setResponseCode(404)
                        blobResponse(sha, content)
                    }
                }
            }
        }

        // Install v1 cleanly first
        val res1 = manager.checkAndDownloadUpdate(testSettings())
        assertTrue(res1.updated)
        assertEquals(v1TreeSha, manager.getStatus().bundleSha)

        // Now server serves a malicious tree with ../evil.js
        serveEvil = true
        try {
            manager.checkAndDownloadUpdate(testSettings())
            fail("Expected SecurityException on path traversal")
        } catch (_: SecurityException) {
            // expected
        }

        // Active bundle MUST remain untouched on v1 and no evil.js written anywhere
        assertEquals(v1TreeSha, manager.getStatus().bundleSha)
        assertNotNull(manager.getActiveBundleDir())
        assertFalse(File(tempDir, "evil.js").exists())
        assertFalse(File(tempDir, "staging/evil.js").exists())
        assertFalse(File(tempDir, "bundles/$evilTreeSha").exists())
    }

    @Test
    fun rollbackToPreviousAndBuiltinAndMarkFailedBlacklist() = runTest {
        val v1Sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        val v2Sha = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"
        var remoteSha = v1Sha

        val blobs = mapOf(
            "idx-1" to "<html>v1</html>",
            "css-1" to "body{opacity:1}",
            "js-1" to "console.log(1);",
            "man-1" to """{"version":"1.0.0"}""",
            "idx-2" to "<html>v2</html>",
            "css-2" to "body{opacity:2}",
            "js-2" to "console.log(2);",
            "man-2" to """{"version":"2.0.0"}""",
        )

        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                return when (path) {
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/main" -> {
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "root",
                              "tree": [
                                {"path": "mobile_web", "mode": "040000", "type": "tree", "sha": "$remoteSha"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/$v1Sha?recursive=1" -> {
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "$v1Sha",
                              "tree": [
                                {"path": "index.html", "mode": "100644", "type": "blob", "sha": "idx-1"},
                                {"path": "app.css", "mode": "100644", "type": "blob", "sha": "css-1"},
                                {"path": "app.js", "mode": "100644", "type": "blob", "sha": "js-1"},
                                {"path": "manifest.json", "mode": "100644", "type": "blob", "sha": "man-1"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    "/repos/inchinaxiaofeng/agent_mail/git/trees/$v2Sha?recursive=1" -> {
                        MockResponse().setResponseCode(200).setBody(
                            """
                            {
                              "sha": "$v2Sha",
                              "tree": [
                                {"path": "index.html", "mode": "100644", "type": "blob", "sha": "idx-2"},
                                {"path": "app.css", "mode": "100644", "type": "blob", "sha": "css-2"},
                                {"path": "app.js", "mode": "100644", "type": "blob", "sha": "js-2"},
                                {"path": "manifest.json", "mode": "100644", "type": "blob", "sha": "man-2"}
                              ]
                            }
                            """.trimIndent(),
                        )
                    }
                    else -> {
                        val sha = path.substringAfterLast('/')
                        val content = blobs[sha] ?: return MockResponse().setResponseCode(404)
                        blobResponse(sha, content)
                    }
                }
            }
        }

        // Install v1 then upgrade to v2
        assertTrue(manager.checkAndDownloadUpdate(testSettings()).updated)
        assertEquals("1.0.0", manager.getStatus().bundleVersion)

        remoteSha = v2Sha
        val resV2 = manager.checkAndDownloadUpdate(testSettings())
        assertTrue(resV2.updated)
        assertEquals(v2Sha, resV2.installedSha)
        assertEquals(v1Sha, resV2.previousSha)
        assertEquals("2.0.0", manager.getStatus().bundleVersion)

        // Rollback one step -> returns to v1
        val afterRollback1 = manager.rollback(toBuiltin = false)
        assertEquals(OtaBundleManager.SOURCE_OTA, afterRollback1.bundleSource)
        assertEquals(v1Sha, afterRollback1.bundleSha)
        assertEquals("1.0.0", afterRollback1.bundleVersion)
        assertTrue(File(manager.getActiveBundleDir()!!, "index.html").readText().contains("v1"))

        // Re-upgrade to v2, then mark v2 failed -> blacklists v2 and falls back to v1!
        assertTrue(manager.checkAndDownloadUpdate(testSettings()).updated)
        assertEquals(v2Sha, manager.getStatus().bundleSha)

        val afterFailed = manager.markCurrentBundleFailed(v2Sha)
        assertEquals(OtaBundleManager.SOURCE_OTA, afterFailed.bundleSource)
        assertEquals(v1Sha, afterFailed.bundleSha)
        assertTrue(v2Sha in afterFailed.failedShas)

        // Subsequent update check sees v2 is blacklisted and skips it
        val skipped = manager.checkAndDownloadUpdate(testSettings())
        assertFalse(skipped.updated)
        assertEquals("failed_sha", skipped.skippedReason)
        assertEquals(v1Sha, manager.getStatus().bundleSha)

        // Rollback to builtin -> clears active OTA completely
        val builtinStatus = manager.rollback(toBuiltin = true)
        assertEquals(OtaBundleManager.SOURCE_BUILTIN, builtinStatus.bundleSource)
        assertEquals("", builtinStatus.bundleSha)
        assertFalse(builtinStatus.hasOtaInstalled)
        assertNull(manager.getActiveBundleDir())
    }

    private fun blobResponse(sha: String, utf8Content: String): MockResponse {
        val b64 = Base64.getEncoder().encodeToString(utf8Content.toByteArray(StandardCharsets.UTF_8))
        return MockResponse().setResponseCode(200).setBody(
            """{"sha":"$sha","encoding":"base64","content":"$b64"}""",
        )
    }
}
