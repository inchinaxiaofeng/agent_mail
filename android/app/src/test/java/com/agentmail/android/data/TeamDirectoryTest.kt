package com.agentmail.android.data

import org.junit.Assert.*
import org.junit.Test

class TeamDirectoryTest {
    private val sid = "T".repeat(26)
    private val human = "human@alice"
    private val agent = "review-bot_2@alice"
    private val seed = TeamDirectory.generateSeed()
    private val dir = TeamDirectory(sid)
    private fun message(id: String, to: String = "all@all", from: String = human) =
        MailMessage(id=id,threadId=id,from=from,to=listOf(to),body="例子\nline 2",subject="示例")
    private fun profile(id: String = "A", owner: String = human, key: String = seed): MailMessage {
        val username = owner.substringAfter('@')
        val spec = dir.profile(username,listOf(owner, "review-bot_2@$username"))
        return dir.sign(message(id,from=owner).copy(
            body=spec.toString(),refs=listOf(TeamDirectory.DIRECTORY)),key)
    }
    private fun rejected(vararg mail: MailMessage) {
        assertThrows(Exception::class.java) { TeamDirectory(sid).verify(mail.toList()) }
    }

    @Test fun pythonSignedDirectoryEntry() {
        // Python team_signing.sign and dump_frontmatter using a throwaway local account.
        val sample = """
            ---
            id: AAAAAAAAAAAAAAAAAAAAAAAAAA
            type: note
            from: "human@sample"
            to:
              - "all@all"
            cc: []
            subject: 新成员加入 · sample
            created_at: "2026-01-05T01:02:03.000Z"
            node: local
            thread_id: AAAAAAAAAAAAAAAAAAAAAAAAAA
            reply_to: null
            plan_id: null
            priority: normal
            expects_reply: false
            repo: ""
            branch: ""
            commit: ""
            touched_files: []
            refs:
              - "amail:directory:v1"
              - "amail:key:PUz4DrXnZ2l4kADxgUyuDNuS+4+p5CzBYtjAl30fjKo="
              - "amail:sig:VrmGvhjk7W6oSZ820huXNvii0k7aDqtFXrQH1B3QAM8GeexTpqk6XgyNckePZPik8Y7J0ad2rIl3Z52AoRgaCQ=="
            ---

            {"kind":"profile","username":"sample","agents":[{"name":"human","type":"human","enabled":true,"capabilities":[]}]}
        """.trimIndent()
        val document = FrontmatterCodec.parseFrontmatter(sample)
        val entry = MailMessage.fromFrontmatter(document.meta,document.body)
        assertEquals(setOf("sample"),dir.verify(listOf(entry)).members.keys)
        assertThrows(Exception::class.java) { TeamDirectory("X".repeat(26)).verify(listOf(entry)) }
        rejected(entry.copy(subject="edited"))
    }

    @Test fun pinAndRequireAgentRegistration() {
        val first=profile()
        val direct=dir.sign(message("B","human@bob",agent).copy(targetSession="one-2.3"),seed)
        val document=FrontmatterCodec.parseFrontmatter(FrontmatterCodec.dumpFrontmatter(direct.toFrontmatter(),direct.body))
        val parsed=MailMessage.fromFrontmatter(document.meta,document.body)
        dir.verify(listOf(parsed,first))
        assertTrue(dir.canWrite(agent,seed))
        assertFalse(dir.canWrite(agent,null))
        assertFalse(dir.canWrite(human,TeamDirectory.generateSeed()))
        assertFalse(dir.canWrite("cc@alice",seed))
        rejected(parsed)
        rejected(first,parsed.copy(targetSession="other"))
        rejected(first,dir.sign(message("B","all@all").copy(targetSession="one"),seed))
        rejected(first,dir.sign(message("B","human@bob","cc@alice"),seed))
        val impostor = profile("C",key=TeamDirectory.generateSeed())
        rejected(first,impostor)
        assertThrows(Exception::class.java) { TeamDirectory(sid).verify(listOf(impostor),dir.keys) }
        assertThrows(Exception::class.java) { TeamDirectory(sid).verify(emptyList(),dir.keys) }
    }

    @Test fun scopeRepliesAndBroadcasts() {
        assertTrue(TeamDirectory.address(agent))
        for (value in listOf("agy","human@all","ALL@all","cc@x--y","cc@user-","all@bob","x@bob@bob"))
            assertFalse(TeamDirectory.address(value))
        val everyone=message("A")
        assertFalse(TeamDirectory.directed(everyone,human))
        assertTrue(TeamDirectory.directed(everyone,agent))
        assertTrue(TeamDirectory.directed(message("B","agents@all"),agent))
        assertFalse(TeamDirectory.directed(message("B","agents@all"),"human@bob"))
        assertFalse(TeamDirectory.directed(message("B","human@all"),agent))
        assertTrue(TeamDirectory.directed(message("B","human@all"),"human@bob"))
        assertFalse(TeamDirectory.directed(message("C","all@bob"),agent))
        assertTrue(TeamDirectory.directed(message("C","all@bob"),"cc@bob"))
        assertTrue(TeamDirectory.replyAllowed(everyone,message("D",human,agent)))
        assertFalse(TeamDirectory.replyAllowed(everyone,message("D","all@all",agent)))
        assertFalse(TeamDirectory.replyAllowed(message("B","human@all"),message("D",human,agent)))
    }

    @Test fun groupsPinCreatorsAndSnapshotMembers() {
        val alice=profile()
        val bobKey=TeamDirectory.generateSeed()
        val bob=profile("B","human@bob",bobKey)
        val raw=message("C").copy(
            refs=listOf(TeamDirectory.DIRECTORY),
            body="""{"kind":"group","name":"rtl","members":["$agent","human@bob"]}""")
        val group=dir.sign(raw,seed)
        val toGroup=message("D","#rtl").copy(refs=listOf("amail:member:human@bob","amail:member:$agent"))
        val delivery=dir.sign(toGroup,seed)
        dir.verify(listOf(alice,bob,group,delivery))
        assertTrue(TeamDirectory.directed(delivery,agent))
        assertFalse(TeamDirectory.directed(delivery,"cc@bob"))
        assertTrue(dir.contacts(human).containsAll(listOf("#rtl",agent,"all@bob","all@all")))
        rejected(alice,bob,group,dir.sign(toGroup.copy(refs=toGroup.refs.drop(1)),seed))
        rejected(alice,bob,group,dir.sign(raw.copy(id="D",threadId="D",from="human@bob"),bobKey))
    }

    @Test fun offlineGroupMailAcceptsOnlyCompletePreviouslySignedRosters() {
        val alice=profile()
        val bobKey=TeamDirectory.generateSeed()
        val bob=profile("B","human@bob",bobKey)
        fun announcement(id:String, name:String, second:String)=message(id).copy(
            refs=listOf(TeamDirectory.DIRECTORY),
            body="""{"kind":"group","name":"$name","members":["human@alice","$second"]}""")
        val old=dir.sign(announcement("C","rtl",agent),seed)
        val latest=dir.sign(announcement("D","rtl","human@bob"),seed)
        fun send(id:String, vararg roster:String) = dir.sign(
            message(id,"#rtl","human@bob").copy(refs=roster.map { TeamDirectory.MEMBER+it }),bobKey)
        val offline=send("E",human,agent)
        val current=send("F",human,"human@bob")
        dir.verify(listOf(current,latest,alice,offline,bob,old))
        assertEquals(listOf(human,"human@bob"),dir.groups["rtl"])
        assertTrue(TeamDirectory.directed(offline,agent))
        assertFalse(TeamDirectory.directed(current,agent))
        rejected(alice,bob,old,latest,send("E",human))
        rejected(alice,bob,old,latest,send("E","human@bob",agent))
        rejected(alice,bob,old,latest,send("E",agent,human))
        rejected(alice,bob,old,latest,send("E",human,agent,agent))
        rejected(alice,bob,announcement("C","rtl",agent),latest,offline)
        rejected(alice,bob,dir.sign(announcement("C","other",agent),seed),latest,offline)
        rejected(alice,bob,latest,offline,dir.sign(announcement("G","rtl",agent),seed))
    }

    @Test fun teamProfilesCannotDowngradeOrMountOtherUsers() {
        val p=ExternalProfile("work",sid,42L,"org/box",human,emptyList(),"test",listOf(agent))
        val info=RepoConnectionInfo("org/box","main",true,true,true,repositoryId=42L)
        val base="""{"external":true,"store_id":"$sid","repository_id":"42"}"""
        for (v in 1..2) p.check(info,base.dropLast(1)+""","addressing":"github-agent-v$v"}""")
        assertThrows(IllegalArgumentException::class.java) { p.check(info,base) }
        assertThrows(IllegalArgumentException::class.java) { p.copy(localAgents=listOf("cc@bob")).validate() }
        assertThrows(IllegalArgumentException::class.java) { p.copy(localAgents=listOf("cc")).validate() }
    }
}
