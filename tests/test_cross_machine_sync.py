from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_BIN = REPO_ROOT / "bin" / "amail"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from tests.test_mcp_server import MCPTestClient
except ImportError:
    from test_mcp_server import MCPTestClient


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("AGENT_MAIL_")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _git_bin() -> str:
    return "/usr/bin/git" if os.path.isfile("/usr/bin/git") else "git"


class TestCrossMachineGitSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.bare_remote = root / "remote.git"
        self.home_a = root / "machine_a_mail"
        self.home_b = root / "machine_b_mail"

        # Create bare remote repository
        proc = subprocess.run(
            [_git_bin(), "init", "--bare", "-b", "main", str(self.bare_remote)],
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        if proc.returncode != 0:
            # Older git fallback without -b
            subprocess.run(
                [_git_bin(), "init", "--bare", str(self.bare_remote)],
                check=True,
                capture_output=True,
                text=True,
                env=_clean_env(),
            )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def run_amail(
        self,
        home: Path,
        node: str,
        args: List[str],
    ) -> Any:
        cmd = [
            sys.executable,
            str(AMAIL_BIN),
            "--home",
            str(home),
            "--node",
            node,
            "--json",
            *args,
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        if proc.returncode != 0:
            self.fail(
                f"amail failed on node={node} (rc={proc.returncode}): {cmd}\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout)

    def git_output(self, repo: Path, args: List[str]) -> str:
        proc = subprocess.run(
            [_git_bin(), *args],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        return proc.stdout.strip()

    def test_three_nodes_only_dispatch_to_registered_local_receivers(self):
        from agent_mail.router import MailRouter
        from agent_mail.store import MailStore
        from agent_mail.watch import MailWatcher
        from agent_mail.sync import sync_store
        from importlib import import_module
        gate = import_module("skills.agent-mail.scripts.agy_autopilot_gate")

        homes = [self.home_a, self.home_b, self.home_a.parent / "machine_c_mail"]
        identities = ["codex", "agy", "cc"]
        stores = []
        for agent, home in zip(identities, homes):
            node = "node-" + agent
            self.run_amail(home, node, ["init", "--git", "--remote", str(self.bare_remote),
                                        "--branch", "main"])
            store = MailStore(home, node=node)
            store.register_agent(agent)
            sync_store(home=home, node=node)
            stores.append(store)
        a, b, c = stores
        # The shared directory of peers grants no local right to run a peer.
        for store in stores:
            sync_store(home=store.home, node=store.node, pull_only=True)
            self.assertEqual(len(store.list_peers()), 3)
            self.assertEqual(MailWatcher(store.home, store.node).poll_once()["watched_agents"], [])
        for agent, store in zip(identities, stores):
            extra = ["--consumer", "agy-sidecar", "--sync"] if agent == "agy" else []
            self.run_amail(store.home, store.node, ["watch", "init", "--agents", agent, *extra])
        msg = a.send_message("codex", ["agy", "cc"], "Review", "Please check", msg_type="question")
        sync_store(home=a.home, node=a.node)
        self.assertFalse(MailWatcher(a.home, a.node).poll_once()["dispatches"])
        self.assertEqual(gate.run_gate(a, "agy", a.tmp_dir)["action"], "not_registered")
        # CC is offline. AGY pulls first, with no local cc or codex process.
        MailRouter(b).register_session(agent="agy", session_id="desk-b", role="router")
        self.assertEqual(MailWatcher(b.home, b.node).poll_once(sync_before=False)["watched_agents"], [])
        def tick():
            return gate.run_gate(b, "agy", b.tmp_dir, launcher=lambda *a, **k: self.fail("cold start"))
        self.assertEqual(tick()["routes"][msg["id"]], "offered")
        self.assertEqual(tick()["routes"][msg["id"]], "offer_pending")
        self.assertEqual(MailRouter(b).list_offers()[0]["target_session"], "desk-b")
        watcher = MailWatcher(c.home, c.node, quiet=True)
        pending = watcher.poll_once(sync_before=True)["dispatches"]
        self.assertEqual([d["status"] for d in pending], ["waiting_for_session"])
        MailRouter(c).register_session(agent="cc", session_id="desk-c", role="router")
        self.assertEqual(watcher.poll_once()["dispatches"][0]["target_session"], "desk-c")
        self.assertEqual(watcher.poll_once()["dispatches"][0]["status"], "offer_pending")
        self.assertEqual(MailRouter(a).list_offers(), [])
        # The return path works with the sender and receiver roles reversed.
        MailRouter(a).register_session(agent="codex", session_id="desk-a",
                                       owned_threads=[msg["thread_id"]])
        reply = c.send_message("cc", "codex", "Follow-up", "Clarify", msg_type="question",
                               reply_to=msg["id"])
        sync_store(home=c.home, node=c.node)
        inbound = MailWatcher(a.home, a.node, quiet=True).poll_once(sync_before=True)
        self.assertEqual([(d["msg_id"], d["target_session"], d["route_level"])
                          for d in inbound["dispatches"]], [(reply["id"], "desk-a", "L2_thread")])
        for store in stores:
            self.assertEqual(self.git_output(store.home, ["ls-files", "tmp/", "watch.local.json"]), "")

    def test_two_machine_concurrent_offline_work_and_crdt_cursor_convergence(self) -> None:
        # ------------------------------------------------------------------
        # Phase 1: Machine A (macbook) initializes store, creates plan & msgs, syncs
        # ------------------------------------------------------------------
        init_a = self.run_amail(
            self.home_a,
            "macbook",
            ["init", "--git", "--remote", str(self.bare_remote), "--branch", "main"],
        )
        self.assertTrue(init_a["created"])
        store_id = init_a["store_id"]
        self.assertTrue(store_id)
        self.assertEqual(init_a["git"]["remote_url"], str(self.bare_remote))

        self.run_amail(
            self.home_a,
            "macbook",
            ["register", "--agent", "agy", "--role", "architect", "--cap", "planning"],
        )
        self.run_amail(
            self.home_a,
            "macbook",
            ["register", "--agent", "cc", "--role", "backend", "--cap", "python,auth"],
        )

        self.run_amail(
            self.home_a,
            "macbook",
            [
                "plan",
                "create",
                "--id",
                "auth-v2",
                "--title",
                "Auth v2 Cross-Machine Rollout",
                "--by",
                "agy",
                "--participants",
                "cc,codex",
                "--repo",
                "webapp",
                "--branch",
                "feat/auth-v2",
                "--body",
                "Coordinate backend implementation and test suite across machines.",
            ],
        )

        msg_proposal = self.run_amail(
            self.home_a,
            "macbook",
            [
                "send",
                "--from",
                "agy",
                "--to",
                "cc,codex",
                "--type",
                "plan.propose",
                "--plan",
                "auth-v2",
                "--subject",
                "Proposal: auth-v2 split",
                "--body",
                "cc owns src/auth/**, codex owns tests/auth/**.",
                "--expects-reply",
            ],
        )
        # Second message to cc so we can test CRDT G-Set cursor union across two machines
        msg_cc_note = self.run_amail(
            self.home_a,
            "macbook",
            [
                "send",
                "--from",
                "agy",
                "--to",
                "cc",
                "--type",
                "note",
                "--plan",
                "auth-v2",
                "--subject",
                "Check legacy session cookie fallback",
                "--body",
                "Keep backward compatibility during rollout.",
            ],
        )

        sync_a1 = self.run_amail(self.home_a, "macbook", ["sync"])
        self.assertTrue(sync_a1["committed"])
        self.assertTrue(sync_a1["pushed"])

        # ------------------------------------------------------------------
        # Phase 2: Machine B (linux-box) joins via init --git --remote + sync
        # ------------------------------------------------------------------
        init_b = self.run_amail(
            self.home_b,
            "linux-box",
            ["init", "--git", "--remote", str(self.bare_remote), "--branch", "main"],
        )
        self.assertEqual(init_b["store_id"], store_id)
        self.assertTrue(init_b["git"]["joined_remote"])

        sync_b1 = self.run_amail(self.home_b, "linux-box", ["sync"])
        self.assertTrue(sync_b1["pulled"])

        # Machine B sees exact same store_id, plan auth-v2, and unread proposal for codex
        plan_b = self.run_amail(self.home_b, "linux-box", ["plan", "show", "auth-v2"])
        self.assertEqual(plan_b["id"], "auth-v2")
        self.assertEqual(plan_b["participants"], ["agy", "cc", "codex"])

        codex_inbox_b1 = self.run_amail(
            self.home_b, "linux-box", ["inbox", "--as", "codex", "--unread"]
        )
        self.assertEqual([m["id"] for m in codex_inbox_b1], [msg_proposal["id"]])

        self.run_amail(
            self.home_b,
            "linux-box",
            ["register", "--agent", "codex", "--role", "qa", "--cap", "testing"],
        )

        # ------------------------------------------------------------------
        # Phase 3: Concurrent offline work on BOTH machines BEFORE syncing
        # ------------------------------------------------------------------

        # Machine A (macbook) offline actions:
        upd_a = self.run_amail(
            self.home_a,
            "macbook",
            [
                "plan",
                "update",
                "auth-v2",
                "--by",
                "cc",
                "--note",
                "Implemented JWT rotation in src/auth/**",
            ],
        )
        claim_a = self.run_amail(
            self.home_a,
            "macbook",
            [
                "claim",
                "acquire",
                "--as",
                "cc",
                "--repo",
                "webapp",
                "--path",
                "src/auth/**",
                "--plan",
                "auth-v2",
                "--ttl",
                "2h",
                "--note",
                "Backend auth changes",
            ],
        )
        msg_handoff = self.run_amail(
            self.home_a,
            "macbook",
            [
                "send",
                "--from",
                "cc",
                "--to",
                "codex",
                "--type",
                "handoff",
                "--plan",
                "auth-v2",
                "--subject",
                "Backend auth ready for integration tests",
                "--body",
                "Please run auth test matrix against feat/auth-v2.",
            ],
        )
        # cc reads + acks msg_proposal on macbook -> cursors/cc__macbook.json
        self.run_amail(
            self.home_a,
            "macbook",
            ["ack", msg_proposal["id"], "--as", "cc", "--force", "--reason", "test fixture"],
        )

        # Machine B (linux-box) concurrent offline actions:
        upd_b = self.run_amail(
            self.home_b,
            "linux-box",
            [
                "plan",
                "update",
                "auth-v2",
                "--by",
                "codex",
                "--note",
                "Added integration test harness in tests/auth/**",
            ],
        )
        claim_b = self.run_amail(
            self.home_b,
            "linux-box",
            [
                "claim",
                "acquire",
                "--as",
                "codex",
                "--repo",
                "webapp",
                "--path",
                "tests/auth/**",
                "--plan",
                "auth-v2",
                "--ttl",
                "2h",
                "--note",
                "Auth integration tests",
            ],
        )
        msg_review = self.run_amail(
            self.home_b,
            "linux-box",
            [
                "send",
                "--from",
                "codex",
                "--to",
                "agy,cc",
                "--type",
                "review.request",
                "--plan",
                "auth-v2",
                "--subject",
                "Review auth-v2 test fixtures",
                "--body",
                "Mock JWKS fixtures are ready for review.",
            ],
        )
        # codex reads + acks msg_proposal on linux-box -> cursors/codex__linux-box.json
        self.run_amail(
            self.home_b,
            "linux-box",
            ["ack", msg_proposal["id"], "--as", "codex", "--force", "--reason", "test fixture"],
        )
        # Same logical agent `cc` reads DIFFERENT message (msg_cc_note) on linux-box -> cursors/cc__linux-box.json
        self.run_amail(
            self.home_b,
            "linux-box",
            ["mark-read", msg_cc_note["id"], "--as", "cc"],
        )

        # ------------------------------------------------------------------
        # Phase 4: Sync Machine A -> Sync Machine B via MCP mail_sync -> Sync Machine A
        # ------------------------------------------------------------------
        sync_a2 = self.run_amail(self.home_a, "macbook", ["sync"])
        self.assertTrue(sync_a2["committed"])
        self.assertTrue(sync_a2["pushed"])

        # Exercise `mail_sync` MCP tool on Machine B (rebases Machine B's concurrent commit cleanly!)
        mcp_b = MCPTestClient(
            args=["--home", str(self.home_b), "--node", "linux-box", "--agent", "codex"]
        )
        try:
            mcp_b.request("initialize", {"protocolVersion": "2025-03-26"})
            mcp_b.notify("notifications/initialized")
            sync_b2_res = mcp_b.call_tool("mail_sync", {})
            self.assertFalse(
                sync_b2_res["isError"],
                msg=f"MCP mail_sync failed: {sync_b2_res}",
            )
            sync_b2 = json.loads(sync_b2_res["content"][0]["text"])
            self.assertTrue(sync_b2["committed"])
            self.assertTrue(sync_b2["pulled"])
            self.assertTrue(sync_b2["pushed"])
        finally:
            rc, stderr = mcp_b.close()
            self.assertEqual(rc, 0)
            self.assertEqual(stderr, "")

        # Machine A pulls Machine B's rebased & pushed commit
        sync_a3 = self.run_amail(self.home_a, "macbook", ["sync"])
        self.assertTrue(sync_a3["pulled"])

        # ------------------------------------------------------------------
        # Phase 5: Verify zero conflicts & full convergence on BOTH machines
        # ------------------------------------------------------------------
        head_a = self.git_output(self.home_a, ["rev-parse", "HEAD"])
        head_b = self.git_output(self.home_b, ["rev-parse", "HEAD"])
        self.assertEqual(head_a, head_b)
        self.assertEqual(self.git_output(self.home_a, ["status", "--porcelain"]), "")
        self.assertEqual(self.git_output(self.home_b, ["status", "--porcelain"]), "")

        expected_all_msg_ids = {
            msg_proposal["id"],
            msg_cc_note["id"],
            msg_handoff["id"],
            msg_review["id"],
        }
        expected_update_ids = {upd_a["id"], upd_b["id"]}
        expected_claim_ids = {claim_a["id"], claim_b["id"]}

        for label, home, node in (
            ("machine_a", self.home_a, "macbook"),
            ("machine_b", self.home_b, "linux-box"),
        ):
            # Exact same store_id
            meta = json.loads((home / ".agent_mail.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["store_id"], store_id, msg=label)

            # All 3 peers present
            peers = self.run_amail(home, node, ["who"])
            self.assertEqual(
                {(p["agent_id"], p["node"]) for p in peers},
                {("agy", "macbook"), ("cc", "macbook"), ("codex", "linux-box")},
                msg=label,
            )

            # Both concurrent plan updates and all 4 linked messages present
            plan = self.run_amail(home, node, ["plan", "show", "auth-v2"])
            self.assertEqual(
                {u["id"] for u in plan["updates"]},
                expected_update_ids,
                msg=label,
            )
            self.assertEqual(
                {m["id"] for m in plan["recent_messages"]},
                expected_all_msg_ids,
                msg=label,
            )
            self.assertEqual(
                {c["id"] for c in plan["active_claims"]},
                expected_claim_ids,
                msg=label,
            )

            # Both claims present in claim list
            claims = self.run_amail(home, node, ["claim", "list"])
            self.assertEqual({c["id"] for c in claims}, expected_claim_ids, msg=label)

            # Both per-node cursor files for `cc` coexist without conflict
            cursor_cc_mac = home / "cursors" / "cc__macbook.json"
            cursor_cc_lin = home / "cursors" / "cc__linux-box.json"
            self.assertTrue(cursor_cc_mac.exists(), msg=label)
            self.assertTrue(cursor_cc_lin.exists(), msg=label)

            # CRDT G-Set union for `cc`:
            # - msg_proposal read+acked (from macbook)
            # - msg_cc_note read (from linux-box)
            # - msg_review still UNREAD
            cc_prop = self.run_amail(
                home, node, ["read", msg_proposal["id"], "--as", "cc"]
            )
            self.assertTrue(cc_prop["is_read"], msg=label)
            self.assertTrue(cc_prop["is_acked"], msg=label)

            cc_note = self.run_amail(
                home, node, ["read", msg_cc_note["id"], "--as", "cc"]
            )
            self.assertTrue(cc_note["is_read"], msg=label)
            self.assertFalse(cc_note["is_acked"], msg=label)

            cc_unread = self.run_amail(
                home, node, ["inbox", "--as", "cc", "--unread"]
            )
            self.assertEqual([m["id"] for m in cc_unread], [msg_review["id"]], msg=label)

            # Verify codex converged state: msg_proposal acked, msg_handoff unread
            codex_unread = self.run_amail(
                home, node, ["inbox", "--as", "codex", "--unread"]
            )
            self.assertEqual(
                [m["id"] for m in codex_unread], [msg_handoff["id"]], msg=label
            )

            # Verify agy converged state: msg_review unread
            agy_unread = self.run_amail(
                home, node, ["inbox", "--as", "agy", "--unread"]
            )
            self.assertEqual([m["id"] for m in agy_unread], [msg_review["id"]], msg=label)


if __name__ == "__main__":
    unittest.main()
