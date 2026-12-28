package com.agentmail.android.data

import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.time.Instant
import java.util.Base64
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class GitHubApiClientTest {

    private lateinit var server: MockWebServer
    private lateinit var tempDir: java.io.File
    private lateinit var settingsStore: SettingsStore
    private lateinit var localCache: LocalCache
    private lateinit var apiClient: GitHubApiClient

    private val fixedInstant = Instant.parse("2026-12-16T06:00:00.000Z")
    private val json = Json { ignoreUnknownKeys = true }

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        tempDir = Files.createTempDirectory("agent_mail_android_test").toFile()
        settingsStore = SettingsStore.inMemory(
            AppSettings(
                owner = "acme",
                repo = "agent_mail_data",
                branch = "main",
                token = "ghp_test_token_123",
                apiBaseUrl = server.url("/").toString().trimEnd('/'),
                agentId = "human",
                nodeName = "android",
            ),
        )
        localCache = LocalCache(tempDir)
        apiClient = GitHubApiClient()
    }

    @After
    fun tearDown() {
        server.shutdown()
        tempDir.deleteRecursively()
    }

    @Test
    fun treeEtag304AndIncrementalBlobFetch() = runTest {
        val msg1Content = FrontmatterCodec.dumpFrontmatter(
            linkedMapOf(
                "id" to "01JMSG00000000000000000001",
                "type" to "blocker",
                "from" to "codex",
                "to" to listOf("human"),
                "cc" to emptyList<String>(),
                "subject" to "Need API key approval",
                "created_at" to "2026-12-16T05:50:00.000Z",
                "node" to "macbook",
                "thread_id" to "01JMSG00000000000000000001",
                "reply_to" to null,
                "plan_id" to null,
                "priority" to "high",
                "expects_reply" to true,
            ),
            "Blocked waiting for decision.\n",
        )
        val msg2Content = FrontmatterCodec.dumpFrontmatter(
            linkedMapOf(
                "id" to "01JMSG00000000000000000002",
                "type" to "status",
                "from" to "agy",
                "to" to listOf("all"),
                "cc" to emptyList<String>(),
                "subject" to "Tests passing",
                "created_at" to "2026-12-16T05:55:00.000Z",
                "node" to "macbook",
                "thread_id" to "01JMSG00000000000000000002",
                "reply_to" to null,
                "plan_id" to null,
                "priority" to "normal",
                "expects_reply" to false,
            ),
            "All 42 tests green.\n",
        )

        val fetchedBlobShas = mutableListOf<String>()
        var treeStep = 1

        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                if (path.startsWith("/repos/acme/agent_mail_data/git/trees/main")) {
                    val ifNoneMatch = request.getHeader("If-None-Match")
                    return when (treeStep) {
                        1 -> MockResponse()
                            .setResponseCode(200)
                            .addHeader("ETag", "W/\"tree-etag-1\"")
                            .setBody(
                                """
                                {
                                  "sha": "tree-sha-1",
                                  "truncated": false,
                                  "tree": [
                                    {"path": "messages/01JMSG00000000000000000001_codex_blocker.md", "mode": "100644", "type": "blob", "sha": "blob-sha-1"}
                                  ]
                                }
                                """.trimIndent(),
                            )
                        2 -> {
                            assertEquals("W/\"tree-etag-1\"", ifNoneMatch)
                            MockResponse().setResponseCode(304)
                        }
                        else -> MockResponse()
                            .setResponseCode(200)
                            .addHeader("ETag", "W/\"tree-etag-2\"")
                            .setBody(
                                """
                                {
                                  "sha": "tree-sha-2",
                                  "truncated": false,
                                  "tree": [
                                    {"path": "messages/01JMSG00000000000000000001_codex_blocker.md", "mode": "100644", "type": "blob", "sha": "blob-sha-1"},
                                    {"path": "messages/01JMSG00000000000000000002_agy_status.md", "mode": "100644", "type": "blob", "sha": "blob-sha-2"}
                                  ]
                                }
                                """.trimIndent(),
                            )
                    }
                }

                if (path == "/repos/acme/agent_mail_data/git/blobs/blob-sha-1") {
                    fetchedBlobShas.add("blob-sha-1")
                    return blobResponse("blob-sha-1", msg1Content)
                }
                if (path == "/repos/acme/agent_mail_data/git/blobs/blob-sha-2") {
                    fetchedBlobShas.add("blob-sha-2")
                    return blobResponse("blob-sha-2", msg2Content)
                }
                return MockResponse().setResponseCode(404)
            }
        }

        val repo = MailRepository(settingsStore, localCache, apiClient, clock = { fixedInstant })

        // 1. Initial sync fetches tree + 1 blob
        val res1 = repo.syncNow()
        assertFalse(res1.notModified)
        assertEquals(1, res1.fetchedBlobCount)
        assertEquals(1, res1.snapshot.messages.size)
        assertEquals(1, res1.newActionableMessages.size)
        assertEquals("01JMSG00000000000000000001", res1.newActionableMessages.first().id)
        assertEquals(listOf("blob-sha-1"), fetchedBlobShas)

        // 2. Second sync gets 304 Not Modified -> 0 blobs fetched
        treeStep = 2
        val res2 = repo.syncNow()
        assertTrue(res2.notModified)
        assertEquals(0, res2.fetchedBlobCount)
        assertEquals(1, res2.snapshot.messages.size)
        assertEquals(listOf("blob-sha-1"), fetchedBlobShas)

        // 3. Third sync adds msg2 -> ONLY blob-sha-2 is fetched incrementally
        treeStep = 3
        val res3 = repo.syncNow()
        assertFalse(res3.notModified)
        assertEquals(1, res3.fetchedBlobCount)
        assertEquals(2, res3.snapshot.messages.size)
        assertEquals(listOf("blob-sha-1", "blob-sha-2"), fetchedBlobShas)
    }

    @Test
    fun crdtCursorUnionAndPlanDerivationAcrossNodes() = runTest {
        val msg1 = FrontmatterCodec.dumpFrontmatter(
            linkedMapOf(
                "id" to "01JMSG00000000000000000010",
                "type" to "question",
                "from" to "agy",
                "to" to listOf("@plan:android-app"),
                "cc" to emptyList<String>(),
                "subject" to "Which minSdk?",
                "created_at" to "2026-12-16T05:10:00.000Z",
                "node" to "macbook",
                "thread_id" to "01JMSG00000000000000000010",
                "plan_id" to "android-app",
                "priority" to "normal",
                "expects_reply" to true,
            ),
            "Should we target minSdk 26?\n",
        )
        val msg2 = FrontmatterCodec.dumpFrontmatter(
            linkedMapOf(
                "id" to "01JMSG00000000000000000020",
                "type" to "review.request",
                "from" to "codex",
                "to" to listOf("human"),
                "cc" to emptyList<String>(),
                "subject" to "Review sync engine",
                "created_at" to "2026-12-16T05:20:00.000Z",
                "node" to "mac-studio",
                "thread_id" to "01JMSG00000000000000000020",
                "plan_id" to "android-app",
                "priority" to "high",
                "expects_reply" to true,
            ),
            "Please review PR.\n",
        )
        val basePlan = FrontmatterCodec.dumpFrontmatter(
            linkedMapOf(
                "id" to "android-app",
                "title" to "Android Client",
                "status" to "active",
                "created_by" to "agy",
                "created_at" to "2026-12-16T04:00:00.000Z",
                "updated_at" to "2026-12-16T04:00:00.000Z",
                "node" to "macbook",
                "participants" to listOf("agy", "codex"),
            ),
            "Build native Android client.\n",
        )
        val planUpdate = FrontmatterCodec.dumpFrontmatter(
            linkedMapOf(
                "id" to "01JUPD00000000000000000001",
                "plan_id" to "android-app",
                "agent_id" to "agy",
                "created_at" to "2026-12-16T05:00:00.000Z",
                "node" to "macbook",
                "status" to "paused",
                "add_participants" to listOf("human"),
            ),
            "Added human reviewer and paused for design sign-off.\n",
        )
        val macCursor = """
            {
              "agent_id": "human",
              "node": "macbook",
              "read_ids": ["01JMSG00000000000000000010"],
              "acked_ids": [],
              "archived_ids": [],
              "updated_at": "2026-12-16T05:15:00.000Z"
            }
        """.trimIndent()
        val androidCursor = """
            {
              "agent_id": "human",
              "node": "android",
              "read_ids": [],
              "acked_ids": ["01JMSG00000000000000000020"],
              "archived_ids": [],
              "updated_at": "2026-12-16T05:25:00.000Z"
            }
        """.trimIndent()

        val blobs = mapOf(
            "sha-m1" to msg1,
            "sha-m2" to msg2,
            "sha-p1" to basePlan,
            "sha-pu1" to planUpdate,
            "sha-c-mac" to macCursor,
            "sha-c-and" to androidCursor,
        )

        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                if (path.startsWith("/repos/acme/agent_mail_data/git/trees/main")) {
                    return MockResponse().setResponseCode(200).setBody(
                        """
                        {
                          "sha": "tree-crdt",
                          "truncated": false,
                          "tree": [
                            {"path": "messages/01JMSG00000000000000000010_agy_question.md", "mode": "100644", "type": "blob", "sha": "sha-m1"},
                            {"path": "messages/01JMSG00000000000000000020_codex_review-request.md", "mode": "100644", "type": "blob", "sha": "sha-m2"},
                            {"path": "plans/android-app/plan.md", "mode": "100644", "type": "blob", "sha": "sha-p1"},
                            {"path": "plans/android-app/updates/01JUPD00000000000000000001_agy.md", "mode": "100644", "type": "blob", "sha": "sha-pu1"},
                            {"path": "cursors/human__macbook.json", "mode": "100644", "type": "blob", "sha": "sha-c-mac"},
                            {"path": "cursors/human__android.json", "mode": "100644", "type": "blob", "sha": "sha-c-and"}
                          ]
                        }
                        """.trimIndent(),
                    )
                }
                val sha = path.substringAfterLast('/')
                val content = blobs[sha] ?: return MockResponse().setResponseCode(404)
                return blobResponse(sha, content)
            }
        }

        val repo = MailRepository(settingsStore, localCache, apiClient, clock = { fixedInstant })
        val snapshot = repo.syncNow().snapshot

        // Plan state derived from append-only update
        val plan = snapshot.planById("android-app")!!
        assertEquals("paused", plan.status)
        assertEquals("active", plan.baseStatus)
        assertEquals(listOf("agy", "codex", "human"), plan.participants)
        assertEquals("2026-12-16T05:00:00.000Z", plan.updatedAt)

        // CRDT G-Set union across human__macbook.json + human__android.json
        assertTrue("msg1 read from macbook cursor", "01JMSG00000000000000000010" in snapshot.readIds)
        assertTrue("msg2 ack implies read from android cursor", "01JMSG00000000000000000020" in snapshot.readIds)
        assertTrue("msg2 acked", "01JMSG00000000000000000020" in snapshot.ackedIds)

        val m1 = snapshot.messageById("01JMSG00000000000000000010")!!
        val m2 = snapshot.messageById("01JMSG00000000000000000020")!!

        // @plan:android-app routes to human because plan update added human as participant!
        assertTrue(m1.isAddressedToMe)
        assertTrue(m1.isRead)
        assertFalse(m1.isAcked)
        assertTrue("m1 expects reply and is unacked -> needs attention", m1.needsAttention)

        assertTrue(m2.isAddressedToMe)
        assertTrue(m2.isRead)
        assertTrue(m2.isAcked)
        assertFalse("m2 is acked -> no longer needs attention", m2.needsAttention)
    }

    @Test
    fun internalBroadcastAliasOnlyNormalizesNewRecipientFields() = runTest {
        server.enqueue(MockResponse().setResponseCode(201).setBody(
            """{"content":{"path":"messages/example.md","sha":"fixture"},"commit":{"sha":"test"}}""",
        ))
        val repo = MailRepository(settingsStore, localCache, apiClient)
        val sent = repo.sendMessage(
            to = listOf("cc, @all", "all", "@allison", "human@all"),
            cc = listOf("@all", "agy", "@all"),
            subject = "Test @all",
            body = "Do not rewrite @all",
            refs = listOf("@all"),
            touchedFiles = listOf("@all"),
        )
        assertEquals(listOf("cc", "all", "@allison", "human@all"), sent.to)
        assertEquals(listOf("all", "agy"), sent.cc)
        assertEquals("Test @all", sent.subject)
        assertEquals("Do not rewrite @all", sent.body.trim())
        assertEquals(listOf("@all"), sent.refs)
        assertEquals(listOf("@all"), sent.touchedFiles)
        assertEquals(1, server.requestCount)
    }

    @Test
    fun repliesCannotExpandBroadcastShorthand() = runTest {
        val parent = MailMessage(id="A".repeat(26), from="cc", to=listOf("human"), subject="Test")
        val old = parent.copy(id="B".repeat(26), from="@all")
        localCache.saveSnapshot(SyncSnapshot(messages=listOf(parent,old)))
        val repo = MailRepository(settingsStore, localCache, apiClient)
        server.enqueue(MockResponse().setResponseCode(400))
        suspend fun rejected(id: String, to: List<String>, cc: List<String> = emptyList()) {
            val error = runCatching {
                repo.sendMessage(to=to,cc=cc,body="Reply",replyTo=id)
            }.exceptionOrNull()
            assertTrue(error is IllegalArgumentException)
        }
        rejected(parent.id, listOf("@all"))
        rejected(parent.id, listOf("cc"), listOf("@all"))
        rejected(old.id, emptyList())
        assertEquals(0, server.requestCount)
    }

    @Test
    fun sendMessagePutFormatAndReplyInheritance() = runTest {
        val parentId = "01JPARENT00000000000000001"
        val parentDoc = FrontmatterCodec.dumpFrontmatter(
            linkedMapOf(
                "id" to parentId,
                "type" to "review.request",
                "from" to "codex",
                "to" to listOf("human"),
                "cc" to emptyList<String>(),
                "subject" to "Auth migration",
                "created_at" to "2026-12-16T05:00:00.000Z",
                "node" to "macbook",
                "thread_id" to parentId,
                "plan_id" to "auth-v2",
                "priority" to "high",
                "expects_reply" to true,
            ),
            "Please check token refresh.\n",
        )
        localCache.putBlob("parent-sha", parentDoc)
        localCache.saveTreeIndex(mapOf("messages/${parentId}_codex_review-request.md" to "parent-sha"))
        localCache.saveSnapshot(
            SyncSnapshot(
                agentId = "human",
                nodeName = "android",
                messages = listOf(
                    MailMessage.fromFrontmatter(
                        FrontmatterCodec.parseFrontmatter(parentDoc).meta,
                        "Please check token refresh.\n",
                    ),
                ),
            ),
        )

        var capturedPath = ""
        var capturedBody = ""
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                capturedPath = request.path.orEmpty()
                capturedBody = request.body.readUtf8()
                return MockResponse().setResponseCode(201).setBody(
                    """{"content":{"path":"messages/reply.md","sha":"reply-blob-sha"},"commit":{"sha":"commit-1"}}""",
                )
            }
        }

        val fixedReplyId = "01JREPLY000000000000000002"
        val repo = MailRepository(
            settingsStore = settingsStore,
            localCache = localCache,
            apiClient = apiClient,
            clock = { fixedInstant },
            idGenerator = { fixedReplyId },
        )

        val sent = repo.sendMessage(
            replyTo = parentId,
            type = "review.result",
            body = "LGTM, ready to merge.",
        )

        assertEquals(
            "/repos/acme/agent_mail_data/contents/messages/${fixedReplyId}_human_review-result.md",
            capturedPath,
        )
        assertEquals(parentId, sent.threadId)
        assertEquals(parentId, sent.replyTo)
        assertEquals("auth-v2", sent.planId)
        assertEquals("Re: Auth migration", sent.subject)
        assertEquals(listOf("codex"), sent.to)

        // Verify base64 PUT payload parses cleanly with FrontmatterCodec
        val putObj = json.decodeFromString<JsonObject>(capturedBody)
        val encoded = putObj["content"]!!.jsonPrimitive.content
        val decodedMarkdown = String(Base64.getMimeDecoder().decode(encoded), StandardCharsets.UTF_8)
        val parsed = FrontmatterCodec.parseFrontmatter(decodedMarkdown)
        assertEquals(fixedReplyId, parsed.meta["id"])
        assertEquals("review.result", parsed.meta["type"])
        assertEquals("human", parsed.meta["from"])
        assertEquals(listOf("codex"), parsed.meta["to"])
        assertEquals("Re: Auth migration", parsed.meta["subject"])
        assertEquals(parentId, parsed.meta["thread_id"])
        assertEquals(parentId, parsed.meta["reply_to"])
        assertEquals("auth-v2", parsed.meta["plan_id"])
        assertEquals("LGTM, ready to merge.\n", parsed.body)

        // Verify local cache updated immediately
        assertEquals(fixedReplyId, repo.snapshotFlow.value.messageById(fixedReplyId)?.id)
    }

    @Test
    fun markMessagesRetriesOnceOnHttp409Conflict() = runTest {
        var getCount = 0
        var putCount = 0
        var finalPutJson = ""

        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                if (request.method == "GET" && path.startsWith("/repos/acme/agent_mail_data/contents/cursors/human__android.json")) {
                    getCount += 1
                    val cursorJson = if (getCount == 1) {
                        """{"agent_id":"human","node":"android","read_ids":["01JOLD00000000000000000001"],"acked_ids":[],"archived_ids":[],"updated_at":"2026-12-16T05:00:00.000Z"}"""
                    } else {
                        """{"agent_id":"human","node":"android","read_ids":["01JOLD00000000000000000001","01JCONCURRENT0000000000002"],"acked_ids":[],"archived_ids":[],"updated_at":"2026-12-16T05:30:00.000Z"}"""
                    }
                    val sha = if (getCount == 1) "sha-stale-1" else "sha-latest-2"
                    val b64 = Base64.getEncoder().encodeToString(cursorJson.toByteArray(StandardCharsets.UTF_8))
                    return MockResponse().setResponseCode(200).setBody(
                        """{"path":"cursors/human__android.json","sha":"$sha","encoding":"base64","content":"$b64"}""",
                    )
                }

                if (request.method == "PUT" && path == "/repos/acme/agent_mail_data/contents/cursors/human__android.json") {
                    putCount += 1
                    val reqBody = request.body.readUtf8()
                    return if (putCount == 1) {
                        MockResponse().setResponseCode(409).setBody("""{"message":"cursors/human__android.json does not match sha-stale-1"}""")
                    } else {
                        finalPutJson = reqBody
                        MockResponse().setResponseCode(200).setBody(
                            """{"content":{"path":"cursors/human__android.json","sha":"sha-merged-3"},"commit":{"sha":"commit-cursor"}}""",
                        )
                    }
                }
                return MockResponse().setResponseCode(404)
            }
        }

        val repo = MailRepository(settingsStore, localCache, apiClient, clock = { fixedInstant })
        val merged = repo.markMessages(
            msgIds = listOf("01JNEW00000000000000000003"),
            read = true,
            ack = true,
        )

        assertEquals("Should fetch cursor twice (initial + 1 retry)", 2, getCount)
        assertEquals("Should PUT cursor twice (409 + retry success)", 2, putCount)

        val putObj = json.decodeFromString<JsonObject>(finalPutJson)
        assertEquals("sha-latest-2", putObj["sha"]!!.jsonPrimitive.content)

        val decodedCursor = String(
            Base64.getMimeDecoder().decode(putObj["content"]!!.jsonPrimitive.content),
            StandardCharsets.UTF_8,
        )
        val uploadedState = json.decodeFromString<CursorState>(decodedCursor)
        assertEquals(
            listOf(
                "01JCONCURRENT0000000000002",
                "01JNEW00000000000000000003",
                "01JOLD00000000000000000001",
            ),
            uploadedState.readIds,
        )
        assertEquals(listOf("01JNEW00000000000000000003"), uploadedState.ackedIds)
        assertEquals(uploadedState.readIds, merged.readIds)
        assertTrue("01JNEW00000000000000000003" in repo.snapshotFlow.value.ackedIds)
    }

    private fun blobResponse(sha: String, utf8Content: String): MockResponse {
        val b64 = Base64.getEncoder().encodeToString(utf8Content.toByteArray(StandardCharsets.UTF_8))
        return MockResponse().setResponseCode(200).setBody(
            """{"sha":"$sha","encoding":"base64","content":"$b64"}""",
        )
    }
}
