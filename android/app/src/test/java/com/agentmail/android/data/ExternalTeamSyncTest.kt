package com.agentmail.android.data

import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.util.Base64
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.*
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.junit.Assert.*
import org.junit.Test

/** Runs the real mailbox, file cache and HTTP codec with a non-network GitHub fixture. */
class ExternalTeamSyncTest {
    private class Secrets:ExternalSecrets {
        private val data=mutableMapOf<String,String?>()
        override fun read(key:String)=data[key]
        override fun save(vararg values:Pair<String,String?>) { data.putAll(values) }
    }
    private class Store(val name:String,val rid:Int,val sid:String) {
        private val manifest="""{"store_id":"$sid","repository_id":"$rid","addressing":"github-agent-v2","external":true}"""
        val files=linkedMapOf(".agent_mail.json" to Base64.getEncoder().encodeToString(manifest.toByteArray()))
        var writes=0
        var interrupt=false
        var isPrivate=true

        fun reply(request:Request, path:String):Pair<Int,String> {
            fun blob(name:String):Pair<Int,String> {
                val content=files[name] ?: return 404 to "{}"
                val sha=files.keys.indexOf(name)
                return 200 to """{"sha":"$sha","content":"$content"}"""
            }
            if(path.isEmpty())return 200 to """{"id":$rid,"full_name":"org/$name","private":$isPrivate,"default_branch":"main"}"""
            if(path=="git/trees/main") {
                val entries=files.keys.mapIndexed { i,n -> """{"path":"$n","type":"blob","mode":"100644","sha":"$i"}""" }
                return 200 to """{"sha":"tree$writes","tree":[${entries.joinToString(",")}]}"""
            }
            if(path.startsWith("git/blobs/"))return blob(files.keys.toList()[path.substringAfterLast('/').toInt()])
            require(path.startsWith("contents/"))
            val file=path.removePrefix("contents/")
            if(request.method=="GET")return blob(file)
            require(request.method=="PUT" && file.startsWith("messages/"))
            writes++
            require(file !in files)
            val buffer=Buffer()
            request.body!!.writeTo(buffer)
            val body=Json.parseToJsonElement(buffer.readUtf8()).jsonObject
            files[file]=body.getValue("content").jsonPrimitive.content
            if(interrupt) {
                interrupt=false
                throw IOException("simulated response loss after write")
            }
            return 201 to "{}"
        }
    }
    private val first=Store("one",1,"A".repeat(26))
    private val second=Store("two",2,"B".repeat(26))
    private val api=GitHubApiClient(OkHttpClient.Builder().addInterceptor { chain ->
        val request=chain.request()
        val path=request.url.encodedPath
        val login=request.header("Authorization")!!.removePrefix("Bearer ")
        val (status,body)=if(path=="/user") 200 to """{"login":"$login"}"""
            else {
                val repo=listOf(first,second).single { path.startsWith("/repos/org/"+it.name) }
                repo.reply(request,path.removePrefix("/repos/org/"+repo.name).trimStart('/'))
            }
        Response.Builder().request(request).protocol(Protocol.HTTP_1_1)
            .code(status).message("fixture").body(body.toResponseBody()).build()
    }.build())
    private fun client(dir:File)=ExternalBoxes(api,Secrets(),dir,{"org/internal"},{ SyncSnapshot() },{})
    private suspend fun ExternalBoxes.action(action:String, vararg args:Pair<String,String>, store:Store=first) =
        call(buildJsonObject {
            put("store_id",store.sid)
            put("action",action)
            for ((k,v) in args) put(k,v)
        })
    private suspend fun ExternalBoxes.join(user:String,store:Store=first,token:String=user) =
        action("add","repository_id" to store.rid.toString(),"repository" to "org/"+store.name,
            "me" to "human@$user","token" to token,"local_agents" to "cc@$user",
            "alias" to store.name,"auto_sync" to "true","register" to "true",store=store)
    private suspend fun ExternalBoxes.send(sender:String,target:String,parent:String="") =
        action("send","identity" to sender,"from_agent" to sender,"to" to target,
            "subject" to "testing","body" to "hello","reply_to" to parent)
            .getValue("delivery").jsonPrimitive.content
    private suspend fun ExternalBoxes.inbox(who:String,store:Store=first) =
        action("list","view" to "inbox","identity" to who,store=store)
            .getValue("messages").jsonArray.map { it.jsonObject }.filter { !it.getValue("directory").jsonPrimitive.boolean }

    @Test fun broadcastAliasIsSignedOnceAndKeepsRepliesScoped()=runTest {
        val root=Files.createTempDirectory("amail_broadcast_fixture").toFile()
        try {
            val alice=client(root.resolve("alice"))
            val bob=client(root.resolve("bob"))
            alice.join("alice")
            bob.join("bob")
            val from="cc@alice"
            for (bad in listOf("", "@ALL", "@allx", "cc@bob,@all")) {
                assertTrue(runCatching { alice.send(from,bad) }.isFailure)
            }
            assertEquals(2,first.writes)
            val sent=alice.action("send","identity" to from,"from_agent" to from,
                "to" to " @all ","subject" to "Review","body" to "Test @all","expects_reply" to "true")
            assertEquals("verified",sent.getValue("delivery").jsonPrimitive.content)
            assertEquals(3,first.writes)
            assertTrue(bob.backgroundSync())
            val message=bob.inbox("human@bob").single()
            val id=message.getValue("id").jsonPrimitive.content
            assertEquals("all@all",message.getValue("to").jsonArray.single().jsonPrimitive.content)
            assertEquals("Test @all",message.getValue("body_preview").jsonPrimitive.content)
            assertTrue(message.getValue("expects_reply").jsonPrimitive.boolean)
            assertTrue(alice.inbox(from).isEmpty())
            suspend fun attention(who:String)=bob.action("list","view" to "attention","identity" to who)
                .getValue("messages").jsonArray.map { it.jsonObject.getValue("id").jsonPrimitive.content }
            assertEquals(listOf(id),attention("human@bob"))
            assertEquals(listOf(id),attention("cc@bob"))
            assertTrue(runCatching { bob.send("human@bob","@all",id) }.isFailure)
            assertTrue(runCatching {
                bob.action("send","identity" to "human@bob","from_agent" to "human@bob",
                    "to" to from,"cc" to "@all","reply_to" to id,"subject" to "Test","body" to "Test")
            }.isFailure)
            assertEquals("verified",bob.send("human@bob",from,id))
            assertTrue(attention("human@bob").isEmpty())
            assertEquals(listOf(id),attention("cc@bob"))
            assertEquals(4,first.writes)
        } finally { root.deleteRecursively() }
    }

    @Test fun signedJoinSyncRecoveryAndIsolation()=runTest {
        val root=Files.createTempDirectory("amail_team_fixture").toFile()
        try {
            val alice=client(root.resolve("alice"))
            val bob=client(root.resolve("bob"))
            val metadata=alice.action("discover","repository" to "org/one","token" to "alice")
            assertEquals(first.sid,metadata.getValue("store_id").jsonPrimitive.content)
            assertEquals("human@alice",metadata.getValue("me").jsonPrimitive.content)
            assertEquals(0,first.writes)
            assertTrue(runCatching { alice.join("alice",token="bob") }.isFailure)
            alice.join("alice")
            alice.join("alice",second)
            bob.join("bob")
            assertTrue(alice.backgroundSync())
            assertEquals(2,first.writes)
            assertEquals(1,second.writes)
            first.interrupt=true
            assertEquals("pending",alice.send("cc@alice","all@all"))
            assertTrue(alice.backgroundSync())
            assertEquals(3,first.writes)
            assertTrue(bob.backgroundSync())
            val id=bob.inbox("human@bob").single().getValue("id").jsonPrimitive.content
            bob.action("mark","id" to id,"identity" to "human@bob","flag" to "read")
            assertTrue(bob.inbox("human@bob").single().getValue("is_read").jsonPrimitive.boolean)
            assertFalse(bob.inbox("cc@bob").single().getValue("is_read").jsonPrimitive.boolean)
            assertEquals("verified",bob.send("cc@bob","cc@alice",id))
            assertTrue(alice.backgroundSync())
            assertEquals(1,alice.inbox("cc@alice").size)
            assertTrue(alice.inbox("cc@alice",second).isEmpty())
            alice.action("configure","local_agents" to "cc@alice,test-bot_1@alice",
                "from_agent" to "human@alice","register" to "true","auto_sync" to "true")
            alice.action("group","from_agent" to "human@alice","name" to "design","members" to "cc@bob")
            assertEquals("verified",alice.send("test-bot_1@alice","#design"))
            assertTrue(bob.backgroundSync())
            assertEquals(2,bob.inbox("cc@bob").size)
            assertEquals(1,bob.inbox("human@bob").size)
            assertEquals(1,second.writes)
            val readOnly=client(root.resolve("another-phone"))
            readOnly.join("alice")
            assertTrue(runCatching { readOnly.send("cc@alice","all@all") }.isFailure)
            assertTrue(runCatching { bob.send("cc@alice","all@all") }.isFailure)
            // Bob has the old signed roster when Alice changes it. His local send first
            // snapshots that roster, then refreshes the remote before pushing the signed mail.
            alice.action("group","from_agent" to "human@alice","name" to "design","members" to "cc@alice,human@alice")
            assertTrue(bob.backgroundSync())
            alice.action("group","from_agent" to "human@alice","name" to "design","members" to "human@alice")
            assertEquals("verified",bob.send("cc@bob","#design"))
            assertTrue(alice.backgroundSync())
            suspend fun designMail(who:String)=alice.inbox(who).filter {
                it.getValue("to").jsonArray.single().jsonPrimitive.content=="#design"
            }.map { it.getValue("id").jsonPrimitive.content }
            val offlineMail=designMail("cc@alice").single()
            assertEquals(offlineMail,designMail("human@alice").single())
            // Bob now knows the latest roster. No second delivery to the removed member.
            assertEquals("verified",bob.send("cc@bob","#design"))
            assertTrue(alice.backgroundSync())
            assertEquals(listOf(offlineMail),designMail("cc@alice"))
            assertEquals(2,designMail("human@alice").size)
            first.isPrivate=false
            assertFalse(alice.backgroundSync())
            assertEquals(11,first.writes)
        } finally { root.deleteRecursively() }
    }
}
