package com.agentmail.android.data

import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import com.agentmail.android.AgentMailApp
import java.io.File
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.*

@Serializable
internal data class ExternalProfile(
    val alias: String, val sid: String, val rid: Long, val repo: String,
    val me: String, val peers: List<String>, val token: String,
) {
    fun settings() = AppSettings(owner=repo.substringBefore('/'),repo=repo.substringAfter('/'),
        token=token,agentId=me,nodeName="local",notificationsEnabled=false)

    fun validate() {
        val name = Regex("[a-z][a-z0-9_-]{0,39}")
        require(alias.matches(name) && alias !in listOf("all","internal"))
        require(sid.matches(Regex("[A-Z0-9]{26}")) && rid>0 && token.isNotBlank())
        require(repo.matches(Regex("[a-zA-Z0-9-]+/[a-zA-Z0-9_][a-zA-Z0-9_.-]*")))
        require(peers.isNotEmpty() && (peers+me).distinct().size==peers.size+1)
        require((peers+me).all { it.matches(name) && it !in listOf("all","internal","codex","agy","cc") })
    }

    fun check(info:RepoConnectionInfo, manifest:String) {
        validate()
        require(info.repositoryId==rid && info.fullName==repo && info.isPrivate && info.defaultBranch=="main")
        val meta=Json.parseToJsonElement(manifest).jsonObject
        require(meta["store_id"]?.jsonPrimitive?.content==sid &&
            meta["repository_id"]?.jsonPrimitive?.content==rid.toString() &&
            meta["external"]?.jsonPrimitive?.boolean==true)
    }
}

private fun JsonObject.field(key:String) = get(key)?.jsonPrimitive?.contentOrNull.orEmpty()

/** External accounts have separate encrypted credentials, caches and local-only flags. */
class ExternalBoxes(private val app:AgentMailApp) {
    private val mutex=Mutex()
    private val api get()=app.apiClient
    private val prefs by lazy {
        EncryptedSharedPreferences.create(app,"external_boxes",
            MasterKey.Builder(app).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM)
    }
    private fun cache(p:ExternalProfile) = LocalCache(File(app.noBackupFilesDir,"boxes/"+p.sid))
    private fun snapshot(p:ExternalProfile) = cache(p).loadSnapshot() ?: SyncSnapshot(agentId=p.me)
    private fun pending(p:ExternalProfile) = prefs.getString("pending-"+p.sid,null)?.let {
        Json.decodeFromString<MailMessage>(it)
    }

    private suspend fun verify(p:ExternalProfile) {
        val s=p.settings()
        val info=api.testConnection(s)
        val manifest=api.getFileShaAndContent(s,".agent_mail.json") ?: error("Missing manifest")
        p.check(info,manifest.content)
    }

    private suspend fun refresh(p:ExternalProfile) {
        verify(p)
        val s=p.settings()
        val cache=cache(p)
        val tree=api.fetchTree(s) as? TreeFetchResult.Updated ?: error("Missing main")
        require(!tree.truncated)
        val files=tree.entries.filterNot { it.path=="messages" && it.type=="tree" }
        require(files.all { it.type=="blob" && it.mode=="100644" && it.size<=262144 })
        val idx=files.associate { it.path to it.sha }
        require(".agent_mail.json" in idx && cache.getTreeIndex().all { idx[it.key]==it.value })
        val before=snapshot(p)
        val items=files.filter { it.path!=".agent_mail.json" }.map { e ->
            require(e.path.matches(Regex("messages/[0-9A-Z]{26}_[a-z0-9_-]+[.]md")))
            val blob=cache.getBlob(e.sha) ?: api.fetchBlob(s,e.sha).also { cache.putBlob(e.sha,it) }
            val parts=FrontmatterCodec.parseFrontmatter(blob)
            require(parts.meta["target_session"]==null)
            val m=MailMessage.fromFrontmatter(parts.meta,parts.body,path=e.path)
            val members=p.peers+p.me
            require(m.from in members && m.to.single() in members && m.to.single()!=m.from &&
                m.cc.isEmpty() && m.refs.isEmpty() && m.touchedFiles.isEmpty() && m.planId.isNullOrEmpty())
            require(e.path=="messages/"+m.id+"_"+UlidGenerator.sanitizeToken(m.from)+"_"+UlidGenerator.sanitizeToken(m.type)+".md")
            m
        }
        val ids=items.associateBy { it.id }
        require(ids.size==items.size)
        items.forEach { m ->
            if(m.replyTo.isNullOrBlank()) require(m.threadId==m.id)
            else {
                val parent=ids[m.replyTo] ?: error("Unknown parent")
                require(parent.threadId==m.threadId && (parent.to+parent.from).toSet()==(m.to+m.from).toSet())
            }
        }
        cache.saveTreeIndex(idx)
        cache.saveSnapshot(before.copy(messages=items,treeSha=tree.treeSha,syncedAt=utcNowIso()))
    }

    private suspend fun flush(p:ExternalProfile) {
        val m=pending(p) ?: return
        val raw=FrontmatterCodec.dumpFrontmatter(m.toFrontmatter(),m.body)
        val s=p.settings()
        verify(p)
        if(api.getFileShaAndContent(s,m.path)==null) {
            api.putFile(s,m.path,raw,"Agent Mail")
        }
        require(api.getFileShaAndContent(s,m.path)?.content==raw)
        refresh(p)
        check(prefs.edit().remove("pending-"+p.sid).commit())
    }

    private fun rows(p:ExternalProfile?, args:JsonObject):List<JsonObject> {
        val snap=if(p==null)app.repository.snapshotFlow.value else snapshot(p)
        val me=p?.me ?: snap.agentId
        val view=args.field("view")
        val queued=p?.let { pending(it) }
        val messages=(snap.messages+listOfNotNull(queued)).distinctBy { it.id }
        return messages.mapNotNull { m ->
            val incoming=me in m.to || (p==null && m.isAddressedToMe)
            val read=m.isRead || m.id in snap.readIds || m.from==me
            val archived=m.isArchived || m.id in snap.archivedIds
            val ack=m.isAcked || m.id in snap.ackedIds
            if(args.field("action")=="thread"){
                if(m.threadId!=args.field("thread_id"))return@mapNotNull null
            }else {
                if(archived!=(view=="archived") || (read && args.field("unread")=="true"))return@mapNotNull null
                if(view=="sent" && m.from!=me || view=="inbox" && !incoming)return@mapNotNull null
                if(view=="attention" && (!incoming || ack || !m.isActionable() ||
                    messages.any { it.from==me && it.replyTo==m.id }))return@mapNotNull null
                if(!(m.from+" "+m.subject+" "+m.body).contains(args.field("q"),true))return@mapNotNull null
            }
            buildJsonObject {
                put("store_id",p?.sid?:"internal");put("mailbox",p?.alias?:"internal")
                put("type",m.type);put("id",m.id);put("thread_id",m.threadId);put("subject",m.subject)
                put("from",m.from);put("to",Json.encodeToJsonElement(m.to));put("created_at",m.createdAt)
                put("body_preview",m.bodyPreview());put("is_read",read);put("is_acked",ack)
                put("is_archived",archived);put("pending",m.id==queued?.id)
                if(args.field("action")=="thread")put("body",m.body)
            }
        }
    }

    suspend fun call(args:JsonObject):JsonObject = mutex.withLock {
        val boxes=Json.decodeFromString<List<ExternalProfile>>(prefs.getString("profiles","[]")!!)
        val sid=args.field("store_id")
        val action=args.field("action")
        when(action) {
            "add" -> {
                val p=ExternalProfile(args.field("alias"),sid,args.field("repository_id").toLong(),
                    args.field("repository"),args.field("me"),args.field("peers").split(",").map { it.trim() },args.field("token"))
                p.validate()
                require(boxes.none { it.sid==sid || it.alias==p.alias || it.rid==p.rid })
                require(!app.settingsStore.getSettings().repoFullName.equals(p.repo,true))
                refresh(p)
                check(prefs.edit().putString("profiles",Json.encodeToString(boxes+p)).commit())
                return@withLock buildJsonObject { put("added",true) }
            }
            "" -> return@withLock buildJsonObject {
                put("boxes",buildJsonArray {
                    boxes.forEach { b -> add(buildJsonObject {
                        put("store_id",b.sid);put("alias",b.alias);put("me",b.me);put("repository",b.repo)
                        put("peers",Json.encodeToJsonElement(b.peers))
                        put("unread",rows(b,buildJsonObject { put("view","inbox");put("unread",true) }).size)
                    }) }
                })
            }
            "list","thread" -> {
                require(sid!="all" || action=="list")
                val entries=boxes.filter { sid=="all" || it.sid==sid }.flatMap { rows(it,args) }+
                    if(sid=="all") rows(null,args) else emptyList()
                val sorted=entries.sortedBy { it.field("created_at") }
                return@withLock buildJsonObject { put("messages",JsonArray(if(action=="list")sorted.reversed() else sorted)) }
            }
        }
        val p=boxes.single { it.sid==sid }
        val snap=snapshot(p)
        when(action) {
            "sync" -> {
                refresh(p)
                if(args.field("pull_only")!="true")flush(p)
                buildJsonObject {
                    put("received",(snapshot(p).messages.size-snap.messages.size).coerceAtLeast(0))
                    put("pending",if(pending(p)==null)0 else 1)
                }
            }
            "mark" -> {
                val id=args.field("id")
                require(snap.messageById(id)!=null)
                val flag=args.field("flag")
                cache(p).saveSnapshot(snap.copy(readIds=snap.readIds+id,
                    ackedIds=if(flag=="ack")snap.ackedIds+id else snap.ackedIds,
                    archivedIds=if(flag=="archive")snap.archivedIds+id else snap.archivedIds))
                buildJsonObject { put("ok",true) }
            }
            "send" -> {
                require(pending(p)==null) { "先同步待发邮件" }
                val to=args.field("to")
                require(args.field("from_agent")==p.me && to in p.peers)
                val parent=args.field("reply_to").takeIf { it.isNotEmpty() }?.let {
                    snap.messageById(it)?.takeIf { m -> m.from==to && p.me in m.to } ?: error("Invalid parent")
                }
                val id=UlidGenerator.generateId()
                val kind=args.field("type").ifBlank { "note" }
                require(kind in listOf("note","handoff","status","decision","question"))
                val message=MailMessage(id=id,from=p.me,to=listOf(to),subject=args.field("subject"),
                    body=args.field("body"),type=kind,expectsReply=kind=="handoff" || args.field("expects_reply")=="true",node="local",createdAt=utcNowIso(),
                    threadId=parent?.threadId?:id,replyTo=parent?.id,
                    path="messages/"+id+"_"+UlidGenerator.sanitizeToken(p.me)+"_"+kind+".md")
                require(message.subject.length in 1..512 && message.body.toByteArray().size in 1..240000)
                check(prefs.edit().putString("pending-"+sid,Json.encodeToString(message)).commit())
                val ok=runCatching { refresh(p);flush(p) }.isSuccess
                buildJsonObject { put("delivery",if(ok)"verified" else "pending");put("error","请核对网络及权限") }
            }
            else -> error("Unsupported external operation")
        }
    }
}
