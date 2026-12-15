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


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("AGENT_MAIL_")
    }
    if extra:
        env.update(extra)
    return env


class TestStoreAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mail_store"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def run_cli(
        self,
        args: List[str],
        *,
        expect_ok: bool = True,
        stdin_text: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(AMAIL_BIN), *args]
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            env=_clean_env(extra_env),
        )
        if expect_ok and proc.returncode != 0:
            self.fail(
                f"Command failed (rc={proc.returncode}): {cmd}\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return proc

    def run_json(
        self,
        args: List[str],
        *,
        expect_ok: bool = True,
        stdin_text: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Any:
        proc = self.run_cli(
            args,
            expect_ok=expect_ok,
            stdin_text=stdin_text,
            extra_env=extra_env,
        )
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail(
                f"Expected JSON output from {args}: {exc}\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

    def test_init_register_who_and_global_flags_positions(self) -> None:
        # Global flags BEFORE subcommand
        init1 = self.run_json(
            ["--home", str(self.home), "--node", "macbook", "--json", "init"]
        )
        self.assertTrue(init1["created"])
        self.assertEqual(init1["node"], "macbook")
        self.assertEqual(init1["home"], str(self.home.resolve()))
        store_id = init1["store_id"]
        self.assertTrue(store_id)
        self.assertTrue((self.home / ".agent_mail.json").exists())
        self.assertTrue((self.home / ".gitignore").exists())

        # Global flags AFTER subcommand (idempotent init)
        init2 = self.run_json(
            ["init", "--home", str(self.home), "--node", "macbook", "--json"]
        )
        self.assertFalse(init2["created"])
        self.assertEqual(init2["store_id"], store_id)

        # Human-readable init output
        proc_hr = self.run_cli(["init", "--home", str(self.home), "--node", "macbook"])
        self.assertIn("Store ready:", proc_hr.stdout)
        self.assertIn(store_id, proc_hr.stdout)

        # Register agents on two nodes; mix global flag positions
        reg1 = self.run_json(
            [
                "--home",
                str(self.home),
                "register",
                "--agent",
                "agy",
                "--role",
                "coordinator",
                "--cap",
                "planning,review",
                "--cap",
                "architecture",
                "--repo",
                "webapp,infra",
                "--note",
                "Primary orchestrator",
                "--node",
                "macbook",
                "--json",
            ]
        )
        self.assertEqual(reg1["agent_id"], "agy")
        self.assertEqual(reg1["node"], "macbook")
        self.assertEqual(reg1["capabilities"], ["planning", "review", "architecture"])
        self.assertEqual(reg1["repos"], ["webapp", "infra"])
        orig_registered_at = reg1["registered_at"]

        # Re-registering same agent on same node preserves registered_at
        reg1_upd = self.run_json(
            [
                "register",
                "--as",
                "agy",
                "--role",
                "lead-coordinator",
                "--home",
                str(self.home),
                "--node",
                "macbook",
                "--json",
            ]
        )
        self.assertEqual(reg1_upd["registered_at"], orig_registered_at)
        self.assertEqual(reg1_upd["role"], "lead-coordinator")

        self.run_json(
            [
                "register",
                "--agent",
                "codex",
                "--role",
                "tester",
                "--cap",
                "qa",
                "--home",
                str(self.home),
                "--node",
                "linux-box",
                "--json",
            ]
        )

        # who lists all peers & filters by --agent
        all_peers = self.run_json(["who", "--home", str(self.home), "--json"])
        self.assertEqual(
            [(p["agent_id"], p["node"]) for p in all_peers],
            [("agy", "macbook"), ("codex", "linux-box")],
        )

        filtered = self.run_json(
            ["--json", "who", "--home", str(self.home), "--agent", "codex"]
        )
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["agent_id"], "codex")

        # Human-readable who
        who_hr = self.run_cli(["who", "--home", str(self.home)])
        self.assertIn("agy@macbook", who_hr.stdout)
        self.assertIn("codex@linux-box", who_hr.stdout)

    def test_plan_lifecycle_and_nested_global_flags(self) -> None:
        self.run_json(["init", "--home", str(self.home), "--node", "macbook", "--json"])

        # Nested global flags placed between/after subcommands
        plan = self.run_json(
            [
                "plan",
                "create",
                "--id",
                "auth-v2",
                "--title",
                "Auth v2 JWT Migration",
                "--by",
                "agy",
                "--participants",
                "cc",
                "--repo",
                "webapp",
                "--branch",
                "feat/auth-v2",
                "--body-file",
                "-",
                "--home",
                str(self.home),
                "--node",
                "macbook",
                "--json",
            ],
            stdin_text="# Auth v2\n\n---\n\nMilestone 1: tokens\n",
        )
        self.assertEqual(plan["id"], "auth-v2")
        self.assertEqual(plan["status"], "active")
        self.assertEqual(plan["participants"], ["agy", "cc"])
        self.assertIn("---", plan["body"])

        # Update plan: add participant + note + status change
        upd = self.run_json(
            [
                "--home",
                str(self.home),
                "--json",
                "plan",
                "update",
                "auth-v2",
                "--by",
                "cc",
                "--note",
                "Implemented JWT middleware",
                "--add-participants",
                "codex",
                "--status",
                "paused",
                "--node",
                "macbook",
            ]
        )
        self.assertEqual(upd["plan_id"], "auth-v2")
        self.assertEqual(upd["effective_status"], "paused")
        self.assertEqual(upd["effective_participants"], ["agy", "cc", "codex"])

        # plan list with and without --status
        listed_all = self.run_json(["plan", "list", "--home", str(self.home), "--json"])
        self.assertEqual(len(listed_all), 1)
        self.assertEqual(listed_all[0]["id"], "auth-v2")
        self.assertEqual(listed_all[0]["status"], "paused")
        self.assertEqual(listed_all[0]["update_count"], 1)

        listed_active = self.run_json(
            ["plan", "list", "--status", "active", "--home", str(self.home), "--json"]
        )
        self.assertEqual(listed_active, [])

        listed_paused = self.run_json(
            ["plan", "list", "--status", "paused", "--home", str(self.home), "--json"]
        )
        self.assertEqual(len(listed_paused), 1)

        # Link a message and claim to verify plan show aggregates them
        self.run_json(
            [
                "send",
                "--from",
                "agy",
                "--to",
                "cc",
                "--type",
                "plan.propose",
                "--plan",
                "auth-v2",
                "--subject",
                "Kickoff auth-v2",
                "--body",
                "Let's start.",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.run_json(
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
                "--home",
                str(self.home),
                "--json",
            ]
        )

        shown = self.run_json(
            ["plan", "show", "auth-v2", "--home", str(self.home), "--json"]
        )
        self.assertEqual(shown["base_status"], "active")
        self.assertEqual(shown["status"], "paused")
        self.assertEqual(shown["participants"], ["agy", "cc", "codex"])
        self.assertEqual(len(shown["updates"]), 1)
        self.assertEqual(len(shown["active_claims"]), 1)
        self.assertEqual(len(shown["recent_messages"]), 1)

        # Human-readable plan show
        show_hr = self.run_cli(["plan", "show", "auth-v2", "--home", str(self.home)])
        self.assertIn("Auth v2 JWT Migration", show_hr.stdout)
        self.assertIn("Implemented JWT middleware", show_hr.stdout)

    def test_send_reply_inbox_read_thread_ack_mark_read_archive(self) -> None:
        self.run_json(["init", "--home", str(self.home), "--node", "macbook", "--json"])
        self.run_json(
            [
                "plan",
                "create",
                "--id",
                "auth-v2",
                "--title",
                "Auth v2",
                "--by",
                "agy",
                "--participants",
                "cc",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        # Add codex via append-only update to verify @plan:auth-v2 uses derived participants
        self.run_json(
            [
                "plan",
                "update",
                "auth-v2",
                "--by",
                "agy",
                "--add-participants",
                "codex",
                "--home",
                str(self.home),
                "--json",
            ]
        )

        # 1. Direct message from agy -> cc (with plan, priority, expects-reply, files, refs)
        m1 = self.run_json(
            [
                "send",
                "--from",
                "agy",
                "--to",
                "cc",
                "--type",
                "plan.propose",
                "--plan",
                "auth-v2",
                "--priority",
                "high",
                "--expects-reply",
                "--subject",
                "Implement token refresh",
                "--body",
                "Please build refresh rotation.",
                "--repo",
                "webapp",
                "--branch",
                "feat/auth-v2",
                "--commit",
                "abc1234",
                "--file",
                "src/auth/token.py,src/auth/refresh.py",
                "--ref",
                "PR#42",
                "--home",
                str(self.home),
                "--node",
                "macbook",
                "--json",
            ]
        )
        self.assertEqual(m1["thread_id"], m1["id"])
        self.assertEqual(m1["plan_id"], "auth-v2")
        self.assertEqual(m1["touched_files"], ["src/auth/token.py", "src/auth/refresh.py"])
        self.assertEqual(m1["refs"], ["PR#42"])

        # 2. Reply using short unique prefix -> inherits thread_id, plan_id, subject, to
        m1_prefix = m1["id"][:12]
        m2 = self.run_json(
            [
                "reply",
                m1_prefix,
                "--from",
                "cc",
                "--type",
                "handoff",
                "--body",
                "Done, ready for review.",
                "--home",
                str(self.home),
                "--node",
                "macbook",
                "--json",
            ]
        )
        self.assertEqual(m2["reply_to"], m1["id"])
        self.assertEqual(m2["thread_id"], m1["id"])
        self.assertEqual(m2["plan_id"], "auth-v2")
        self.assertEqual(m2["subject"], "Re: Implement token refresh")
        self.assertEqual(m2["to"], ["agy"])

        # Replying again to m2 should NOT produce "Re: Re: ..."
        m3 = self.run_json(
            [
                "reply",
                m2["id"][:12],
                "--from",
                "agy",
                "--body",
                "Looks great!",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertEqual(m3["subject"], "Re: Implement token refresh")
        self.assertEqual(m3["thread_id"], m1["id"])
        self.assertEqual(m3["to"], ["cc"])

        # 3. @plan:auth-v2 addressing (received by cc & codex, excluded from sender agy)
        m_plan = self.run_json(
            [
                "send",
                "--from",
                "agy",
                "--to",
                "@plan:auth-v2",
                "--type",
                "status",
                "--plan",
                "auth-v2",
                "--subject",
                "Plan checkpoint",
                "--body",
                "Halfway done.",
                "--home",
                str(self.home),
                "--json",
            ]
        )

        # 4. Broadcast `all` (received by cc, codex, outsider; excluded from sender agy)
        m_all = self.run_json(
            [
                "send",
                "--from",
                "agy",
                "--to",
                "all",
                "--type",
                "decision",
                "--subject",
                "CI policy update",
                "--body",
                "Run unittest on 3.9+.",
                "--home",
                str(self.home),
                "--json",
            ]
        )

        # 5. Self-addressed message (agy -> agy): SHOULD appear in agy's unread inbox!
        m_self = self.run_json(
            [
                "send",
                "--from",
                "agy",
                "--to",
                "agy",
                "--type",
                "note",
                "--subject",
                "Reminder to self",
                "--body",
                "Check release tag.",
                "--home",
                str(self.home),
                "--json",
            ]
        )

        # Verify sender exclusion + self-addressed inclusion for agy
        agy_inbox = self.run_json(
            ["inbox", "--as", "agy", "--unread", "--home", str(self.home), "--json"]
        )
        agy_ids = [m["id"] for m in agy_inbox]
        self.assertIn(m2["id"], agy_ids)
        self.assertIn(m_self["id"], agy_ids)
        self.assertNotIn(m1["id"], agy_ids)
        self.assertNotIn(m_plan["id"], agy_ids)
        self.assertNotIn(m_all["id"], agy_ids)

        # --include-sent brings sender's own messages back
        agy_with_sent = self.run_json(
            ["inbox", "--as", "agy", "--include-sent", "--home", str(self.home), "--json"]
        )
        self.assertIn(m1["id"], [m["id"] for m in agy_with_sent])
        self.assertIn(m_all["id"], [m["id"] for m in agy_with_sent])

        # Verify @plan:auth-v2 delivery: codex gets m_plan + m_all, outsider only gets m_all
        codex_inbox = self.run_json(
            ["inbox", "--as", "codex", "--unread", "--home", str(self.home), "--json"]
        )
        self.assertEqual({m["id"] for m in codex_inbox}, {m_plan["id"], m_all["id"]})

        outsider_inbox = self.run_json(
            ["inbox", "--as", "outsider", "--unread", "--home", str(self.home), "--json"]
        )
        self.assertEqual([m["id"] for m in outsider_inbox], [m_all["id"]])

        # Verify inbox filters: --plan, --type, --from
        cc_plan_only = self.run_json(
            [
                "inbox",
                "--as",
                "cc",
                "--plan",
                "auth-v2",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertEqual({m["id"] for m in cc_plan_only}, {m1["id"], m3["id"], m_plan["id"]})

        cc_type_only = self.run_json(
            [
                "inbox",
                "--as",
                "cc",
                "--type",
                "decision",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertEqual([m["id"] for m in cc_type_only], [m_all["id"]])

        cc_from_only = self.run_json(
            [
                "inbox",
                "--as",
                "cc",
                "--from",
                "agy",
                "--type",
                "plan.propose",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertEqual([m["id"] for m in cc_from_only], [m1["id"]])

        # read by prefix without mark-read, then with --mark-read
        r1 = self.run_json(
            ["read", m1_prefix, "--as", "cc", "--home", str(self.home), "--json"]
        )
        self.assertEqual(r1["id"], m1["id"])
        self.assertFalse(r1["is_read"])
        self.assertFalse(r1["is_acked"])

        r1_read = self.run_json(
            [
                "read",
                m1_prefix,
                "--as",
                "cc",
                "--mark-read",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertTrue(r1_read["is_read"])
        self.assertFalse(r1_read["is_acked"])

        # thread lookup via reply prefix returns all 3 messages in chronological order
        thread = self.run_json(
            [
                "thread",
                m2["id"][:12],
                "--as",
                "cc",
                "--mark-read",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertEqual(thread["thread_id"], m1["id"])
        self.assertEqual(thread["plan_id"], "auth-v2")
        self.assertEqual(thread["count"], 3)
        self.assertEqual(
            [m["id"] for m in thread["messages"]],
            [m1["id"], m2["id"], m3["id"]],
        )
        self.assertTrue(all(m["is_read"] for m in thread["messages"]))

        # ack implies read
        ack_res = self.run_json(
            [
                "ack",
                m_plan["id"][:12],
                "--as",
                "cc",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertEqual(ack_res["updated_ids"], [m_plan["id"]])
        self.assertTrue(ack_res["read"])
        self.assertTrue(ack_res["ack"])

        r_plan = self.run_json(
            ["read", m_plan["id"], "--as", "cc", "--home", str(self.home), "--json"]
        )
        self.assertTrue(r_plan["is_read"])
        self.assertTrue(r_plan["is_acked"])

        # mark-read --archive hides message from default inbox, visible with --include-archived
        mr_res = self.run_json(
            [
                "mark-read",
                m_all["id"][:12],
                "--as",
                "cc",
                "--archive",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertTrue(mr_res["archive"])
        self.assertEqual(mr_res["updated_ids"], [m_all["id"]])

        cc_default_inbox = self.run_json(
            ["inbox", "--as", "cc", "--home", str(self.home), "--json"]
        )
        self.assertNotIn(m_all["id"], [m["id"] for m in cc_default_inbox])

        cc_archived_inbox = self.run_json(
            [
                "inbox",
                "--as",
                "cc",
                "--include-archived",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        archived_map = {m["id"]: m for m in cc_archived_inbox}
        self.assertIn(m_all["id"], archived_map)
        self.assertTrue(archived_map[m_all["id"]]["is_archived"])
        self.assertTrue(archived_map[m_all["id"]]["is_read"])

        # cc now has 0 unread messages
        cc_unread = self.run_json(
            ["inbox", "--as", "cc", "--unread", "--home", str(self.home), "--json"]
        )
        self.assertEqual(cc_unread, [])

        # Human-readable read & thread output smoke check
        read_hr = self.run_cli(["read", m1["id"], "--as", "cc", "--home", str(self.home)])
        self.assertIn("Implement token refresh", read_hr.stdout)
        thread_hr = self.run_cli(["thread", m1["id"], "--home", str(self.home)])
        self.assertIn("Message 3/3", thread_hr.stdout)

    def test_claims_exact_prefix_glob_conflicts_force_and_release(self) -> None:
        self.run_json(["init", "--home", str(self.home), "--node", "macbook", "--json"])

        # cc acquires two claims: an exact file and a glob subtree
        c1 = self.run_json(
            [
                "claim",
                "acquire",
                "--as",
                "cc",
                "--repo",
                "webapp",
                "--path",
                "src/config.py",
                "--path",
                "src/auth/**",
                "--branch",
                "feat/auth-v2",
                "--plan",
                "auth-v2",
                "--ttl",
                "1h",
                "--note",
                "Refactoring auth & config",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertTrue(c1["is_active"])
        self.assertEqual(c1["paths"], ["src/config.py", "src/auth/**"])

        # 1. Exact overlap conflict -> exit 2 + conflict JSON payload
        p_exact = self.run_cli(
            [
                "claim",
                "acquire",
                "--as",
                "codex",
                "--repo",
                "webapp",
                "--path",
                "src/config.py",
                "--home",
                str(self.home),
                "--json",
            ],
            expect_ok=False,
        )
        self.assertEqual(p_exact.returncode, 2)
        payload_exact = json.loads(p_exact.stdout)
        self.assertFalse(payload_exact["ok"])
        self.assertEqual(payload_exact["error"], "claim_conflict")
        self.assertEqual(len(payload_exact["conflicts"]), 1)
        self.assertEqual(payload_exact["conflicts"][0]["id"], c1["id"])
        self.assertEqual(
            payload_exact["conflicts"][0]["overlapping_paths"],
            [{"requested": "src/config.py", "existing": "src/config.py"}],
        )

        # 2. Glob overlap conflict (src/auth/** vs src/auth/jwt/verify.py)
        p_glob = self.run_cli(
            [
                "claim",
                "acquire",
                "--as",
                "codex",
                "--repo",
                "webapp",
                "--path",
                "src/auth/jwt/verify.py",
                "--home",
                str(self.home),
                "--json",
            ],
            expect_ok=False,
        )
        self.assertEqual(p_glob.returncode, 2)
        payload_glob = json.loads(p_glob.stdout)
        self.assertEqual(payload_glob["error"], "claim_conflict")
        self.assertEqual(
            payload_glob["conflicts"][0]["overlapping_paths"],
            [{"requested": "src/auth/jwt/verify.py", "existing": "src/auth/**"}],
        )

        # 3. Directory prefix overlap conflict (acquire src/billing, peer tries src/billing/invoice.py)
        c_dir = self.run_json(
            [
                "claim",
                "acquire",
                "--as",
                "cc",
                "--repo",
                "webapp",
                "--path",
                "src/billing",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        p_prefix = self.run_cli(
            [
                "claim",
                "acquire",
                "--as",
                "codex",
                "--repo",
                "webapp",
                "--path",
                "src/billing/invoice.py",
                "--home",
                str(self.home),
                "--json",
            ],
            expect_ok=False,
        )
        self.assertEqual(p_prefix.returncode, 2)
        self.assertEqual(json.loads(p_prefix.stdout)["conflicts"][0]["id"], c_dir["id"])

        # Non-overlapping path succeeds cleanly
        c_tests = self.run_json(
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
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertTrue(c_tests["is_active"])

        # --force overrides conflict and returns exit 0 with conflicts attached
        c_forced = self.run_json(
            [
                "claim",
                "acquire",
                "--as",
                "codex",
                "--repo",
                "webapp",
                "--path",
                "src/auth/login.py",
                "--force",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertTrue(c_forced["is_active"])
        self.assertEqual(len(c_forced["conflicts"]), 1)
        self.assertEqual(c_forced["conflicts"][0]["id"], c1["id"])

        # claim list filtering
        active_all = self.run_json(["claim", "list", "--home", str(self.home), "--json"])
        self.assertEqual(len(active_all), 4)

        active_codex = self.run_json(
            ["claim", "list", "--agent", "codex", "--home", str(self.home), "--json"]
        )
        self.assertEqual({c["id"] for c in active_codex}, {c_tests["id"], c_forced["id"]})

        # Non-owner release fails without --force
        p_bad_rel = self.run_cli(
            [
                "claim",
                "release",
                c1["id"][:12],
                "--as",
                "codex",
                "--home",
                str(self.home),
                "--json",
            ],
            expect_ok=False,
        )
        self.assertEqual(p_bad_rel.returncode, 1)

        # Owner releases c1 by short prefix
        rel1 = self.run_json(
            [
                "claim",
                "release",
                c1["id"][:12],
                "--as",
                "cc",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertEqual(rel1["status"], "released")
        self.assertEqual(rel1["released_by"], "cc")
        self.assertFalse(rel1["is_active"])

        # Default claim list excludes released claim; --all includes it
        active_after = self.run_json(["claim", "list", "--home", str(self.home), "--json"])
        self.assertNotIn(c1["id"], [c["id"] for c in active_after])

        with_inactive = self.run_json(
            ["claim", "list", "--all", "--home", str(self.home), "--json"]
        )
        self.assertIn(c1["id"], [c["id"] for c in with_inactive])

        # Once cc released c1, another agent can acquire src/config.py without conflict
        c_reacq = self.run_json(
            [
                "claim",
                "acquire",
                "--as",
                "agy",
                "--repo",
                "webapp",
                "--path",
                "src/config.py",
                "--home",
                str(self.home),
                "--json",
            ]
        )
        self.assertTrue(c_reacq["is_active"])
        self.assertNotIn("conflicts", c_reacq)


if __name__ == "__main__":
    unittest.main()
