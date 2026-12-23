package com.agentmail.android.data

import org.junit.Assert.*
import org.junit.Test

class ExternalProfileTest {
    private val sid = "A".repeat(26)
    private val profile = ExternalProfile("partner", sid, 42L, "owner/box", "human", listOf("alice","bob"), "test")
    private val info = RepoConnectionInfo("owner/box","main",true,true,true,repositoryId=42L)
    private val manifest = """{"external":true,"store_id":"$sid","repository_id":"42"}"""

    @Test fun checksPinnedRepoAndMailbox() {
        profile.check(info, manifest)
        for (bad in listOf(info.copy(isPrivate=false),info.copy(repositoryId=43L),
            info.copy(defaultBranch="other"),info.copy(fullName="owner/other"))) {
            assertThrows(IllegalArgumentException::class.java) { profile.check(bad,manifest) }
        }
        assertThrows(IllegalArgumentException::class.java) { profile.check(info,manifest.replace(sid,"Z".repeat(26))) }
    }
    @Test fun rejectRoleAndPathConfusion() {
        for (bad in listOf(profile.copy(me="codex"),profile.copy(peers=listOf("human")),
            profile.copy(peers=listOf("all")),profile.copy(sid="../main"),profile.copy(repo="a/b/c"))) {
            assertThrows(IllegalArgumentException::class.java) { bad.validate() }
        }
    }
}
