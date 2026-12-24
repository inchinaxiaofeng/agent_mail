package com.agentmail.android.data

import com.google.crypto.tink.subtle.Ed25519Sign
import com.google.crypto.tink.subtle.Ed25519Verify
import java.util.Base64
import kotlinx.serialization.json.*

/** Address and signed directory rules for one private repository. No cross-store fallbacks. */
internal class TeamDirectory(val storeId: String) {
    companion object {
        const val DIRECTORY = "amail:directory:v1"
        const val MEMBER = "amail:member:"
        private const val KEY = "amail:key:"
        private const val SIG = "amail:sig:"
        private val handle = Regex("[a-z][a-z0-9_-]{0,39}")
        private val login = Regex("[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?")
        private val reserved = setOf("all", "agents", "internal")
        val broadcasts = listOf("all@all", "human@all", "agents@all")

        fun address(value: String): Boolean {
            val agent = value.substringBefore('@')
            val owner = value.substringAfter('@', "")
            return agent.matches(handle) && agent !in reserved && owner.matches(login) && owner != "all" && "--" !in owner
        }

        fun directed(m: MailMessage, recipient: String): Boolean {
            if (!address(recipient) || m.from == recipient) return false
            val dest = m.to.singleOrNull() ?: return false
            return when (dest) {
                recipient, "all@all", "all@" + recipient.substringAfter('@') -> true
                "human@all" -> recipient.startsWith("human@")
                "agents@all" -> !recipient.startsWith("human@")
                else -> dest.startsWith("#") && MEMBER + recipient in m.refs
            }
        }

        fun replyAllowed(parent: MailMessage, message: MailMessage): Boolean {
            val target = message.to.singleOrNull() ?: return false
            return message.from != target &&
                ((target == parent.from && directed(parent, message.from)) ||
                 (message.from == parent.from && target == parent.to.singleOrNull() && address(target)))
        }

        private fun encode(bytes: ByteArray) = Base64.getEncoder().encodeToString(bytes)
        private fun decode(s: String) = Base64.getDecoder().decode(s).also { require(encode(it) == s) }
        fun generateSeed(): String = encode(Ed25519Sign.KeyPair.newKeyPair().privateKey)
        fun publicKey(seed: String) = encode(Ed25519Sign.KeyPair.newKeyPairFromSeed(decode(seed)).publicKey)
    }

    val keys = mutableMapOf<String, String>()
    val members = mutableMapOf<String, JsonObject>()
    val groups = mutableMapOf<String, List<String>>()
    private val owners = mutableMapOf<String, String>()
    private val active = mutableSetOf<String>()

    fun contacts(me: String): List<String> = (active.filterNot { it == me }.sorted() +
        broadcasts + keys.keys.sorted().map { "all@$it" } + groups.keys.sorted().map { "#$it" })

    private fun canonical(m: MailMessage): ByteArray {
        val fields = listOf("amail-v2", storeId, m.id, m.type, m.from, m.to.single(),
            m.threadId, m.replyTo.orEmpty(), m.createdAt, m.priority,
            if (m.expectsReply) "1" else "0", m.repo, m.targetSession.orEmpty(), m.subject)
        require((fields + m.refs).none { '\n' in it || '\r' in it })
        require(m.refs.none { ',' in it })
        return (fields + m.body.trimEnd('\n') + m.refs.joinToString(",")).joinToString("\n").toByteArray()
    }

    fun sign(m: MailMessage, seed: String): MailMessage {
        require(m.refs.none { it.startsWith(KEY) || it.startsWith(SIG) })
        val keyed = m.copy(refs=m.refs + (KEY + publicKey(seed)))
        val sig = Ed25519Sign(decode(seed)).sign(canonical(keyed))
        return keyed.copy(refs=keyed.refs + (SIG + encode(sig)))
    }

    fun profile(username: String, addresses: List<String>): JsonObject = buildJsonObject {
        put("kind","profile")
        put("username",username)
        put("agents",buildJsonArray {
            addresses.sorted().forEach {
                val agent = it.substringBefore('@')
                add(buildJsonObject {
                    put("name",agent)
                    put("type",if (agent == "human") "human" else "custom")
                    put("enabled",true)
                    put("capabilities",JsonArray(emptyList()))
                })
            }
        })
    }

    /** Mounting on one phone never removes or rewrites agents declared on other clients. */
    fun extendProfile(username: String, addresses: List<String>): JsonObject? {
        require("human@$username" in addresses && addresses.all {
            address(it) && it.substringAfter('@') == username
        })
        val existing = members[username] ?: return profile(username,addresses)
        val agents = existing.getValue("agents").jsonArray
        val names = agents.map { it.jsonObject.getValue("name").jsonPrimitive.content }
        val additional = addresses.filterNot { it.substringBefore('@') in names }
        if (additional.isEmpty()) return null
        require(agents.size + additional.size <= 100)
        return buildJsonObject {
            existing.forEach { (k,v) -> put(k,v) }
            put("agents",JsonArray(agents + profile(username,additional).getValue("agents").jsonArray))
        }
    }

    fun group(username: String, name: String, addresses: List<String>): JsonObject? {
        val selected=addresses.distinct().sorted()
        require(name.matches(handle) && username in keys && owners.getOrDefault(name,username) == username)
        require(selected.size in 1..100 && selected.all { it in active })
        if (groups[name] == selected) return null
        return buildJsonObject {
            put("kind","group")
            put("name",name)
            put("members",JsonArray(selected.map { JsonPrimitive(it) }))
        }
    }

    /** Replay in ID order. Keep the previous snapshot on any trust or schema failure. */
    fun verify(messages: List<MailMessage>, pinned: Map<String,String> = emptyMap()): TeamDirectory {
        val seen = mutableSetOf<String>()
        // Offline senders may still address an older, complete roster. Only owner-signed
        // announcements already replayed for this exact group can authorize a snapshot.
        val validSnapshots = mutableMapOf<String,MutableSet<List<String>>>()
        for (m in messages.sortedBy { it.id }) {
            require(seen.add(m.id) && address(m.from) && m.to.size == 1 && m.to.single() != m.from)
            require(m.refs.size >= 2 && m.refs.last().startsWith(SIG))
            val keyed = m.copy(refs=m.refs.dropLast(1))
            require(keyed.refs.last().startsWith(KEY))
            val key = keyed.refs.last().removePrefix(KEY)
            val actor = m.from.substringAfter('@')
            require(pinned.getOrDefault(actor,key) == key && keys.getOrDefault(actor,key) == key)
            Ed25519Verify(decode(key)).verify(decode(m.refs.last().removePrefix(SIG)), canonical(keyed))
            val refs = keyed.refs.dropLast(1)
            val dest = m.to.single()
            if (refs == listOf(DIRECTORY)) {
                require(m.type == "note" && dest == "all@all" && m.from == "human@$actor" &&
                    m.replyTo == null && m.id == m.threadId && !m.expectsReply && m.targetSession == null)
                val obj = Json.parseToJsonElement(m.body).jsonObject
                when (obj.getValue("kind").jsonPrimitive.content) {
                    "profile" -> {
                        require(obj.getValue("username").jsonPrimitive.content == actor)
                        val agents = obj.getValue("agents").jsonArray
                        require(agents.size in 1..100)
                        val addresses = agents.map { entry ->
                            val a = entry.jsonObject
                            val name = a.getValue("name").jsonPrimitive.also { require(it.isString) }.content
                            val type = a["type"]?.jsonPrimitive?.content ?: "custom"
                            val enabled = a["enabled"]?.jsonPrimitive?.also { require(!it.isString) }?.boolean ?: true
                            val caps = a["capabilities"]?.jsonArray ?: emptyList()
                            require(type.matches(handle) && (name != "human" || (type == "human" && enabled)))
                            require(caps.size <= 32 && caps.all {
                                it.jsonPrimitive.isString && it.jsonPrimitive.content.length in 1..128
                            })
                            "$name@$actor"
                        }
                        require(m.from in addresses && addresses.all(::address) && addresses.distinct() == addresses)
                        keys[actor] = key
                        active.removeAll { it.substringAfter('@') == actor }
                        agents.forEachIndexed { index, agent ->
                            if (agent.jsonObject["enabled"]?.jsonPrimitive?.boolean != false) active.add(addresses[index])
                        }
                        members[actor] = obj
                    }
                    "group" -> {
                        val name = obj.getValue("name").jsonPrimitive.content
                        require(actor in keys && name.matches(handle) && owners.getOrDefault(name,actor) == actor)
                        val members = obj.getValue("members").jsonArray.map { it.jsonPrimitive.content }
                        require(members.size in 1..100 && members.all(::address))
                        owners[name] = actor
                        val roster = members.distinct().sorted()
                        groups[name] = roster
                        validSnapshots.getOrPut(name) { mutableSetOf() }.add(roster.map { MEMBER + it })
                    }
                    else -> error("Unknown directory announcement")
                }
            } else {
                require(m.from in active)
                require(m.targetSession == null || (address(dest) &&
                    m.targetSession.matches(Regex("[a-zA-Z0-9_.-]{1,128}"))))
                if (dest.startsWith("#")) {
                    require(refs in validSnapshots[dest.drop(1)].orEmpty()) { "Group snapshot mismatch" }
                } else {
                    require(refs.isEmpty() && (address(dest) || dest in broadcasts ||
                        (dest.startsWith("all@") && address("human@" + dest.drop(4)))))
                }
            }
        }
        require(keys.entries.containsAll(pinned.entries))
        return this
    }

    fun canWrite(me: String, seed: String?) = me in active && seed != null &&
        publicKey(seed) == keys[me.substringAfter('@')]
}
