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
    val localAgents: List<String> = emptyList(), val autoSync: Boolean = false,
) {
    companion object {
        val repositoryName=Regex("[a-zA-Z0-9-]+/[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
    }
    val team get() = TeamDirectory.address(me)
    val identities get() = listOf(me) + localAgents
    fun settings() = AppSettings(owner=repo.substringBefore('/'),repo=repo.substringAfter('/'),
        token=token,agentId=me,nodeName="local",notificationsEnabled=false)

    fun validate() {
        val name = Regex("[a-z][a-z0-9_-]{0,39}")
        require(alias.matches(name) && alias !in listOf("all","internal"))
        require(sid.matches(Regex("[A-Z0-9]{26}")) && rid>0 && token.isNotBlank())
        require(repo.matches(repositoryName))
        if (team) {
            require(identities.size <= 100 && identities.distinct() == identities && identities.all {
                TeamDirectory.address(it) && it.substringAfter('@') == me.substringAfter('@')
            })
            require(peers.all(TeamDirectory::address))
            return
        }
        require(localAgents.isEmpty())
        require(peers.isNotEmpty() && (peers+me).distinct().size==peers.size+1)
        require((peers+me).all { it.matches(name) && it !in listOf("all","internal","codex","agy","cc") })
    }

    fun check(info:RepoConnectionInfo, manifest:String) {
        validate()
        require(info.repositoryId==rid && info.fullName==repo && info.isPrivate && info.defaultBranch=="main")
        val meta=Json.parseToJsonElement(manifest).jsonObject
        val mode = meta["addressing"]?.jsonPrimitive?.contentOrNull
        require(if (team) mode in listOf("github-agent-v1","github-agent-v2") else mode == null)
        require(meta["store_id"]?.jsonPrimitive?.content==sid &&
            meta["repository_id"]?.jsonPrimitive?.content==rid.toString() &&
            meta["external"]?.jsonPrimitive?.boolean==true)
    }
}

private fun JsonObject.field(key:String) = get(key)?.jsonPrimitive?.contentOrNull.orEmpty()

internal interface ExternalSecrets {
    fun read(key:String):String?
    fun save(vararg values:Pair<String,String?>)
}

private class EncryptedExternalSecrets(private val app:AgentMailApp):ExternalSecrets {
    private val prefs by lazy {
        EncryptedSharedPreferences.create(app,"external_boxes",
            MasterKey.Builder(app).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM)
    }
    override fun read(key:String)=prefs.getString(key,null)
    override fun save(vararg values:Pair<String,String?>) {
        val update=prefs.edit()
        values.forEach { (key,value) -> update.putString(key,value) }
        check(update.commit())
    }
}

/** External accounts have separate encrypted credentials, caches and local-only flags. */
class ExternalBoxes internal constructor(
    private val api:GitHubApiClient,
    private val secrets:ExternalSecrets,
    private val root:File,
    private val internalRepo:()->String,
    private val internalSnapshot:()->SyncSnapshot,
    private val schedule:()->Unit,
) {
    constructor(app:AgentMailApp):this(
        app.apiClient,EncryptedExternalSecrets(app),app.noBackupFilesDir,
        { app.settingsStore.getSettings().repoFullName },{ app.repository.snapshotFlow.value },
        { com.agentmail.android.sync.ExternalSyncWorker.schedule(app) })

    private val mutex=Mutex()
    private val directories = mutableMapOf<String,TeamDirectory>()
    private fun directory(p:ExternalProfile) = directories.getOrPut(p.sid) {
        TeamDirectory(p.sid).verify(snapshot(p).messages,pins(p))
    }
    private fun pins(p:ExternalProfile) = Json.decodeFromString<Map<String,String>>(
        secrets.read("pins-"+p.sid) ?: "{}")
    private fun seed(p:ExternalProfile) = secrets.read("sign-"+p.me.substringAfter('@'))
    private fun contacts(p:ExternalProfile, me:String):List<String> =
        if (p.team) directory(p).contacts(me) else p.peers
    private fun identity(p:ExternalProfile,args:JsonObject):String =
        (if (args.field("store_id")=="all") args["identities"]?.jsonObject?.field(p.sid).orEmpty()
         else args.field("identity")).ifBlank { p.me }.also { require(it in p.identities) }
    private fun scopedId(p: ExternalProfile?, me:String, id:String) =
        if (p?.team == true) "$me/$id" else id
    private fun cache(p:ExternalProfile) = LocalCache(File(root,"boxes/"+p.sid))
    private fun snapshot(p:ExternalProfile) = cache(p).loadSnapshot() ?: SyncSnapshot(agentId=p.me)
    private fun pending(p:ExternalProfile) = secrets.read("pending-"+p.sid)?.let {
        Json.decodeFromString<MailMessage>(it)
    }

    private suspend fun verify(p:ExternalProfile):FileContentResult {
        val s=p.settings()
        val info=api.testConnection(s)
        val manifest=api.getFileShaAndContent(s,".agent_mail.json") ?: error("Missing manifest")
        p.check(info,manifest.content)
        return manifest
    }

    private suspend fun refresh(p:ExternalProfile) {
        val manifest=verify(p)
        val s=p.settings()
        val cache=cache(p)
        val tree=api.fetchTree(s) as? TreeFetchResult.Updated ?: error("Missing main")
        require(!tree.truncated)
        val files=tree.entries.filterNot { it.path=="messages" && it.type=="tree" }
        require(files.all { it.type=="blob" && it.mode=="100644" && it.size<=262144 })
        val idx=files.associate { it.path to it.sha }
        require(idx[".agent_mail.json"]==manifest.sha && cache.getTreeIndex().all { idx[it.key]==it.value })
        val before=snapshot(p)
        val items=files.filter { it.path!=".agent_mail.json" }.map { e ->
            require(e.path.matches(Regex("messages/[0-9A-Z]{26}_[a-z0-9_-]+[.]md")))
            val blob=cache.getBlob(e.sha) ?: api.fetchBlob(s,e.sha).also { cache.putBlob(e.sha,it) }
            val parts=FrontmatterCodec.parseFrontmatter(blob)
            val m=MailMessage.fromFrontmatter(parts.meta,parts.body,path=e.path)
            val members=p.peers+p.me
            require(m.type in MESSAGE_TYPES && m.to.size == 1 && m.id.matches(Regex("[0-9A-Z]{26}")) &&
                m.cc.isEmpty() && m.touchedFiles.isEmpty() && m.planId.isNullOrEmpty() &&
                m.branch.isEmpty() && m.commit.isEmpty())
            if (!p.team) require(m.from in members && m.to.single() in members &&
                m.to.single()!=m.from && m.refs.isEmpty() && m.targetSession==null)
            require(e.path=="messages/"+m.id+"_"+UlidGenerator.sanitizeToken(m.from)+"_"+UlidGenerator.sanitizeToken(m.type)+".md")
            m
        }
        val ids=items.associateBy { it.id }
        require(ids.size==items.size)
        items.forEach { m ->
            require(ids[m.threadId]?.replyTo == null && m.threadId in ids)
            if(m.replyTo.isNullOrBlank()) require(m.threadId==m.id)
            else {
                val parent=ids[m.replyTo] ?: error("Unknown parent")
                require(parent.threadId==m.threadId && parent.id != m.id)
                if(p.team) require(TeamDirectory.replyAllowed(parent,m))
                else require((parent.to+parent.from).toSet()==(m.to+m.from).toSet())
            }
        }
        if (p.team) {
            val verified = TeamDirectory(p.sid).verify(items,pins(p))
            secrets.save("pins-"+p.sid to Json.encodeToString(verified.keys.toMap()))
            directories[p.sid] = verified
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
            if(p.team) {
                require(api.authenticatedLogin(s) == p.me.substringAfter('@'))
                require(m.from in p.identities && seed(p)?.let(TeamDirectory::publicKey) ==
                    m.refs[m.refs.lastIndex-1].removePrefix("amail:key:"))
                TeamDirectory(p.sid).verify(snapshot(p).messages+m,pins(p))
            }
            api.putFile(s,m.path,raw,"Agent Mail")
        }
        require(api.getFileShaAndContent(s,m.path)?.content==raw)
        refresh(p)
        secrets.save("pending-"+p.sid to null)
    }

    private suspend fun saveProfile(boxes:List<ExternalProfile>, p:ExternalProfile,
                                    announcement:JsonObject?=null):JsonObject {
        require(pending(p)?.from?.let { it in p.identities } != false) { "请先同步待发邮件" }
        val updated=if (boxes.any { it.sid==p.sid }) boxes.map { if (it.sid==p.sid) p else it } else boxes+p
        val save=mutableMapOf("profiles" to Json.encodeToString(updated))
        if (announcement != null) {
            require(p.team && p.me.startsWith("human@") && pending(p)==null)
            val owner = p.me.substringAfter('@')
            val dir = directory(p)
            require(owner !in dir.keys || dir.canWrite(p.me,seed(p)))
            val privateSeed = seed(p) ?: TeamDirectory.generateSeed()
            val title=when {
                announcement.field("kind")=="group" -> "群组更新 · #"+announcement.field("name")
                owner !in dir.keys -> "新成员加入 · $owner"
                else -> "Agent 目录更新 · $owner"
            }
            val id = UlidGenerator.generateId()
            val mail = dir.sign(MailMessage(id=id,from=p.me,to=listOf("all@all"),
                subject=title,body=announcement.toString(),
                node="local",createdAt=utcNowIso(),threadId=id,refs=listOf(TeamDirectory.DIRECTORY),
                path="messages/"+id+"_"+UlidGenerator.sanitizeToken(p.me)+"_note.md"),privateSeed)
            TeamDirectory(p.sid).verify(snapshot(p).messages+mail,pins(p))
            save["sign-"+owner]=privateSeed
            save["pending-"+p.sid]=Json.encodeToString(mail)
        }
        secrets.save(*save.toList().toTypedArray())
        if (p.autoSync) schedule()
        if (announcement != null) runCatching { flush(p) }
        return buildJsonObject {
            put("added",true);put("announced",announcement != null);put("pending",pending(p)!=null)
        }
    }

    private fun rows(p:ExternalProfile?, args:JsonObject, snap:SyncSnapshot =
        if(p==null) internalSnapshot() else snapshot(p)):List<JsonObject> {
        val me=if (p==null) snap.agentId else identity(p,args)
        val view=args.field("view")
        val queued=p?.let { pending(it) }
        val messages=(snap.messages+listOfNotNull(queued)).distinctBy { it.id }
        return messages.mapNotNull { m ->
            val incoming=if(p?.team == true) TeamDirectory.directed(m,me) else me in m.to || (p==null && m.isAddressedToMe)
            val flagId=scopedId(p,me,m.id)
            val read=m.isRead || flagId in snap.readIds || m.from==me
            val archived=m.isArchived || flagId in snap.archivedIds
            val ack=m.isAcked || flagId in snap.ackedIds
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
                put("incoming",incoming);put("expects_reply",m.expectsReply)
                put("directory", TeamDirectory.DIRECTORY in m.refs)
                put("body_preview",m.bodyPreview());put("is_read",read);put("is_acked",ack)
                put("is_archived",archived);put("pending",m.id==queued?.id)
                if(args.field("action")=="thread")put("body",m.body)
            }
        }
    }

    suspend fun backgroundSync():Boolean = mutex.withLock {
        val boxes=Json.decodeFromString<List<ExternalProfile>>(secrets.read("profiles") ?: "[]")
        var complete=true
        for (p in boxes.filter { it.autoSync }) {
            try {
                refresh(p)
                flush(p)
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (_: Exception) {
                complete=false
            }
        }
        complete
    }

    suspend fun call(args:JsonObject):JsonObject = mutex.withLock {
        val boxes=Json.decodeFromString<List<ExternalProfile>>(secrets.read("profiles") ?: "[]")
        val sid=args.field("store_id")
        val action=args.field("action")
        fun list(key:String) = args.field(key).split(",").map { it.trim() }.filter { it.isNotBlank() }
        when(action) {
            "discover" -> {
                val repo=args.field("repository")
                val token=args.field("token")
                require(repo.matches(ExternalProfile.repositoryName) && token.isNotBlank())
                val settings=AppSettings(owner=repo.substringBefore('/'),repo=repo.substringAfter('/'),token=token)
                val info=api.testConnection(settings)
                require(info.isPrivate && info.fullName==repo && info.defaultBranch=="main")
                val file=api.getFileShaAndContent(settings,".agent_mail.json") ?: error("Missing manifest")
                val meta=Json.parseToJsonElement(file.content).jsonObject
                val id=meta.field("store_id")
                require(id.matches(Regex("[A-Z0-9]{26}")) && info.repositoryId>0 &&
                    meta.field("repository_id")==info.repositoryId.toString() && meta["external"]?.jsonPrimitive?.boolean==true)
                val mode=meta["addressing"]?.jsonPrimitive?.contentOrNull
                require(mode==null || mode in listOf("github-agent-v1","github-agent-v2"))
                val me=if (mode!=null) "human@"+api.authenticatedLogin(settings) else ""
                return@withLock buildJsonObject {
                    put("store_id",id);put("repository_id",info.repositoryId.toString());put("me",me)
                }
            }
            "add" -> {
                val p=ExternalProfile(args.field("alias"),sid,args.field("repository_id").toLong(),
                    args.field("repository"),args.field("me"),list("peers"),args.field("token"),
                    list("local_agents"),args.field("auto_sync")=="true")
                p.validate()
                require(boxes.none { it.sid==sid || it.alias==p.alias || it.rid==p.rid })
                require(!internalRepo().equals(p.repo,true))
                if (p.team) require(api.authenticatedLogin(p.settings()) == p.me.substringAfter('@'))
                refresh(p)
                val owner=p.me.substringAfter('@')
                val spec=if (p.team && args.field("register")=="true" && owner !in directory(p).keys)
                    directory(p).extendProfile(owner,p.identities) else null
                return@withLock saveProfile(boxes,p,spec)
            }
            "" -> return@withLock buildJsonObject {
                put("boxes",buildJsonArray {
                    boxes.forEach { b -> add(buildJsonObject {
                        put("store_id",b.sid);put("alias",b.alias);put("me",b.me);put("repository",b.repo)
                        put("peers",Json.encodeToJsonElement(contacts(b,if (b.team) "" else b.me)))
                        put("team",b.team);put("auto_sync",b.autoSync)
                        if (b.team) {
                            val dir = directory(b)
                            put("identities",Json.encodeToJsonElement(b.identities))
                            put("can_register",b.me.startsWith("human@") &&
                                (b.me.substringAfter('@') !in dir.keys || dir.canWrite(b.me,seed(b))))
                            put("members",JsonArray(dir.members.values.toList()))
                            put("groups",buildJsonArray { dir.groups.forEach { (name,members) ->
                                add(buildJsonObject { put("name",name);put("members",Json.encodeToJsonElement(members)) })
                            } })
                            put("writable",Json.encodeToJsonElement(b.identities.filter { dir.canWrite(it,seed(b)) }))
                        }
                        put("unread",rows(b,buildJsonObject { put("view","inbox");put("unread",true) }).size)
                    }) }
                })
            }
            "list","thread" -> {
                require(sid!="all" || action=="list")
                val unread=mutableMapOf<String,Int>()
                val entries=boxes.filter { sid=="all" || it.sid==sid }.flatMap { b ->
                    val snap=snapshot(b)
                    if (action=="list") {
                        val me=identity(b,args)
                        unread[b.sid]=snap.messages.count { m ->
                            val id=scopedId(b,me,m.id)
                            (if (b.team) TeamDirectory.directed(m,me) else me in m.to) &&
                                id !in snap.readIds && id !in snap.archivedIds && m.from!=me
                        }
                    }
                    rows(b,args,snap)
                } + if(sid=="all") rows(null,args) else emptyList()
                val sorted=entries.sortedBy { it.field("created_at") }
                return@withLock buildJsonObject {
                    put("messages",JsonArray(if(action=="list")sorted.reversed() else sorted))
                    if (action=="list") put("unread",Json.encodeToJsonElement(unread))
                }
            }
        }
        val p=boxes.single { it.sid==sid }
        val snap=snapshot(p)
        when(action) {
            "configure" -> {
                val updated=p.copy(localAgents=list("local_agents"),autoSync=args.field("auto_sync")=="true")
                updated.validate()
                val announcement=if (p.team && args.field("register")=="true") {
                    require(p.me.startsWith("human@") && args.field("from_agent")==p.me)
                    refresh(p)
                    directory(p).extendProfile(p.me.substringAfter('@'),updated.identities)
                } else null
                saveProfile(boxes,updated,announcement)
            }
            "group" -> {
                require(p.team && p.me.startsWith("human@") && args.field("from_agent")==p.me)
                refresh(p)
                val announcement=directory(p).group(p.me.substringAfter('@'),args.field("name"),list("members"))
                saveProfile(boxes,p,announcement)
            }
            "sync" -> {
                refresh(p)
                if(args.field("pull_only")!="true")flush(p)
                buildJsonObject {
                    put("received",(snapshot(p).messages.size-snap.messages.size).coerceAtLeast(0))
                    put("pending",if(pending(p)==null)0 else 1)
                }
            }
            "mark" -> {
                val id=scopedId(p,identity(p,args),args.field("id"))
                require(snap.messageById(args.field("id"))!=null)
                val flag=args.field("flag")
                cache(p).saveSnapshot(snap.copy(readIds=snap.readIds+id,
                    ackedIds=if(flag=="ack")snap.ackedIds+id else snap.ackedIds,
                    archivedIds=if(flag=="archive")snap.archivedIds+id else snap.archivedIds))
                buildJsonObject { put("ok",true) }
            }
            "send" -> {
                require(pending(p)==null) { "先同步待发邮件" }
                // Only a newly composed team letter accepts the shorthand.
                // Pending envelopes, replies and signed history keep their original addresses.
                if (p.team) require(args["cc"] in listOf(null, JsonNull, JsonPrimitive(""), JsonArray(emptyList()))) {
                    "团队邮件不支持抄送"
                }
                val requested=args.field("to")
                val to=if (p.team && args.field("reply_to").isEmpty() && requested.trim()=="@all")
                    "all@all" else requested
                val me=identity(p,args)
                require(args.field("from_agent")==me && to in contacts(p,me))
                if(p.team) require(directory(p).canWrite(me,seed(p)))
                val parent=args.field("reply_to").takeIf { it.isNotEmpty() }?.let {
                    snap.messageById(it)?.takeIf { m -> m.from==to && (if(p.team) TeamDirectory.directed(m,me) else me in m.to) } ?: error("Invalid parent")
                }
                val id=UlidGenerator.generateId()
                val kind=args.field("type").ifBlank { "note" }
                require(kind in listOf("note","handoff","status","decision","question"))
                val refs = if(p.team && to.startsWith("#"))
                    directory(p).groups.getValue(to.drop(1)).map { TeamDirectory.MEMBER+it } else emptyList()
                val raw=MailMessage(id=id,refs=refs,from=me,to=listOf(to),subject=args.field("subject"),
                    body=args.field("body").replace("\r\n","\n").replace("\r","\n"),type=kind,expectsReply=kind=="handoff" || args.field("expects_reply")=="true",node="local",createdAt=utcNowIso(),
                    threadId=parent?.threadId?:id,replyTo=parent?.id,
                    path="messages/"+id+"_"+UlidGenerator.sanitizeToken(me)+"_"+kind+".md")
                require(raw.subject.none { it=='\r' || it=='\n' } && raw.body.isNotBlank())
                val message=if(p.team) directory(p).sign(raw,seed(p)!!) else raw
                require(message.subject.length in 1..512 && message.body.toByteArray().size in 1..240000)
                secrets.save("pending-"+sid to Json.encodeToString(message))
                val ok=runCatching { refresh(p);flush(p) }.isSuccess
                buildJsonObject { put("delivery",if(ok)"verified" else "pending");put("error","请核对网络及权限") }
            }
            else -> error("Unsupported external operation")
        }
    }
}
