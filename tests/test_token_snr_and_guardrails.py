from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_BIN = REPO_ROOT / "bin" / "amail"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.guard import (
    MARKER_END,
    MARKER_START,
    _parse_remote_org_repo,
    check_guard,
    install_guard,
    uninstall_guard,
)
from agent_mail.output import PRESERVE_BOOL_KEYS, dump_compact_json, prune_output
from agent_mail.router import MailRouter
from agent_mail.store import ClaimConflictError, MailStore
from agent_mail import sync as sync_mod
from agent_mail.sync import init_git_sync, sync_store

try:
    from tests.test_mcp_server import MCPTestClient
except ImportError:
    from test_mcp_server import MCPTestClient


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_MAIL_")}
    env.pop("AMAIL_ALLOW_CLAIM_CONFLICT", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _git_bin() -> str:
    return "/usr/bin/git" if os.path.isfile("/usr/bin/git") else "git"


def _run_git(cwd: Path, args: List[str], extra_env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_git_bin(), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_clean_env(extra_env),
    )


def _run_amail(
    home: Path,
    args: List[str],
    *,
    node: str = "macbook",
    extra_env: Optional[Dict[str, str]] = None,
    stdin_text: Optional[str] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(AMAIL_BIN), "--home", str(home), "--node", node, *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=_clean_env(extra_env),
    )


class TestTokenSNRAndSchema(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="macbook")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_prune_output_rules_and_preserved_booleans(self) -> None:
        # Root empty list is preserved
        self.assertEqual(prune_output([]), [])
        self.assertEqual(dump_compact_json([]), "[]")

        # All status boolean keys are preserved even when False
        status_payload = {k: False for k in PRESERVE_BOOL_KEYS}
        pruned_status = prune_output(status_payload)
        self.assertEqual(pruned_status, status_payload)

        # Empty values and default non-status keys are stripped recursively
        raw = {
            "id": "01ABC",
            "none_val": None,
            "empty_str": "",
            "empty_list": [],
            "empty_dict": {},
            "nested_all_empty": {"a": None, "b": ""},
            "priority": "normal",
            "expects_reply": False,
            "is_archived": False,
            "is_expired": False,
            "is_read": False,
            "count": 0,
            "nested": {
                "priority": "high",
                "expects_reply": True,
                "is_archived": True,
                "is_expired": True,
                "blank": "",
            },
        }
        pruned = prune_output(raw)
        self.assertEqual(
            pruned,
            {
                "id": "01ABC",
                "is_read": False,
                "count": 0,
                "nested": {
                    "priority": "high",
                    "expects_reply": True,
                    "is_archived": True,
                    "is_expired": True,
                },
            },
        )
        compact = dump_compact_json(raw)
        self.assertNotIn("\n", compact)
        self.assertNotIn(": ", compact)
        self.assertEqual(json.loads(compact), pruned)

    def test_cli_compact_vs_pretty_send_receipt_and_session_accept(self) -> None:
        # Default --json on send: compact single-line, no body echo, no default/empty keys
        p_send = _run_amail(
            self.home,
            [
                "send",
                "--from",
                "agy",
                "--to",
                "cc",
                "--type",
                "handoff",
                "--subject",
                "Ship auth",
                "--body",
                "Very long body that should not be echoed back.",
                "--repo",
                "webapp",
                "--branch",
                "feat/auth",
                "--commit",
                "deadbeef",
                "--file",
                "src/auth.py,src/login.py",
                "--ref",
                "PR#99",
                "--json",
            ],
        )
        self.assertEqual(p_send.returncode, 0, msg=p_send.stderr)
        self.assertEqual(len(p_send.stdout.strip().splitlines()), 1)
        sent = json.loads(p_send.stdout)
        self.assertNotIn("body", sent)
        self.assertNotIn("priority", sent)
        self.assertNotIn("expects_reply", sent)
        self.assertNotIn("cc", sent)
        self.assertEqual(sent["commit"], "deadbeef")
        self.assertEqual(sent["touched_files"], ["src/auth.py", "src/login.py"])
        self.assertEqual(sent["refs"], ["PR#99"])

        # --json --pretty on send: multi-line indented, unpruned, keeps body
        p_pretty = _run_amail(
            self.home,
            [
                "send",
                "--from",
                "agy",
                "--to",
                "cc",
                "--subject",
                "Pretty test",
                "--body",
                "Body kept when pretty.",
                "--json",
                "--pretty",
            ],
        )
        self.assertEqual(p_pretty.returncode, 0, msg=p_pretty.stderr)
        self.assertGreater(len(p_pretty.stdout.strip().splitlines()), 3)
        pretty_msg = json.loads(p_pretty.stdout)
        self.assertEqual(pretty_msg["body"], "Body kept when pretty.")
        self.assertEqual(pretty_msg["priority"], "normal")
        self.assertFalse(pretty_msg["expects_reply"])

        # Inbox includes commit & touched_files coordinates
        p_inbox = _run_amail(self.home, ["inbox", "--as", "cc", "--json"])
        self.assertEqual(p_inbox.returncode, 0, msg=p_inbox.stderr)
        inbox = json.loads(p_inbox.stdout)
        by_id = {m["id"]: m for m in inbox}
        self.assertEqual(by_id[sent["id"]]["commit"], "deadbeef")
        self.assertEqual(by_id[sent["id"]]["touched_files"], ["src/auth.py", "src/login.py"])
        self.assertFalse(by_id[sent["id"]]["is_read"])
        self.assertFalse(by_id[sent["id"]]["is_acked"])
        self.assertNotIn("is_archived", by_id[sent["id"]])

        # CLI session accept omits offer.msg_summary by default, preserves it with --pretty
        router = MailRouter(self.store)
        router.register_session(agent="cc", session_id="cc-w1", role="router")
        dec1 = router.route_message(
            self.store.read_message(sent["id"]), agent="cc"
        )
        p_acc = _run_amail(
            self.home,
            ["session", "accept", dec1["offer"]["offer_id"], "--session", "cc-w1", "--json"],
        )
        self.assertEqual(p_acc.returncode, 0, msg=p_acc.stderr)
        acc = json.loads(p_acc.stdout)
        self.assertNotIn("msg_summary", acc["offer"])
        self.assertEqual(acc["message"]["id"], sent["id"])
        self.assertIn("Very long body", acc["message"]["body"])

        dec2 = router.route_message(
            self.store.read_message(pretty_msg["id"]), agent="cc"
        )
        p_acc_pretty = _run_amail(
            self.home,
            [
                "session",
                "accept",
                dec2["offer"]["offer_id"],
                "--session",
                "cc-w1",
                "--json",
                "--pretty",
            ],
        )
        self.assertEqual(p_acc_pretty.returncode, 0, msg=p_acc_pretty.stderr)
        acc_pretty = json.loads(p_acc_pretty.stdout)
        self.assertIn("msg_summary", acc_pretty["offer"])
        self.assertEqual(acc_pretty["message"]["id"], pretty_msg["id"])

    def test_bare_at_plan_matching_and_lazy_plan_loading(self) -> None:
        self.store.create_plan(
            plan_id="p-alpha",
            title="Alpha",
            created_by="agy",
            participants=["cc"],
        )
        # Direct message: _plan_ids_for_agent should NOT be called
        m_direct = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            subject="Direct",
            body="No plan addressing.",
        )
        with mock.patch.object(
            self.store, "_plan_ids_for_agent", wraps=self.store._plan_ids_for_agent
        ) as spy:
            inbox = self.store.list_inbox("cc")
            self.assertEqual([m["id"] for m in inbox], [m_direct["id"]])
            spy.assert_not_called()

        # Bare @plan addressing with plan_id="p-alpha" reaches participant cc, not outsider
        m_bare_plan = self.store.send_message(
            from_agent="agy",
            to=["@plan"],
            plan_id="p-alpha",
            subject="Bare plan broadcast",
            body="For all plan participants.",
        )
        cc_ids = {m["id"] for m in self.store.list_inbox("cc")}
        self.assertIn(m_bare_plan["id"], cc_ids)
        outsider_ids = {m["id"] for m in self.store.list_inbox("outsider")}
        self.assertNotIn(m_bare_plan["id"], outsider_ids)

    def test_mcp_compact_json_schema_and_deduplication(self) -> None:
        client = MCPTestClient(["--home", str(self.home), "--node", "macbook", "--agent", "cc"])
        self.addCleanup(client.close)
        client.request("initialize", {"protocolVersion": "2025-03-26"})
        client.notify("notifications/initialized")

        tools = {t["name"]: t for t in client.request("tools/list")["result"]["tools"]}
        inbox_props = tools["mail_inbox"]["inputSchema"]["properties"]
        self.assertIn("include_archived", inbox_props)
        self.assertIn("include_body", inbox_props)
        self.assertEqual(inbox_props["include_archived"]["type"], "boolean")
        self.assertEqual(inbox_props["include_body"]["type"], "boolean")
        self.assertIn(
            "does not mark read unless mark_read=true",
            tools["mail_read"]["description"],
        )

        # mail_send returns compact JSON without body echo
        send_res = client.call_tool(
            "mail_send",
            {
                "from_agent": "agy",
                "to": ["cc"],
                "subject": "MCP slim check",
                "body": "Secret body not echoed",
                "commit": "cafebabe",
                "touched_files": ["agent_mail/output.py"],
            },
        )
        self.assertFalse(send_res["isError"])
        raw_text = send_res["content"][0]["text"]
        self.assertNotIn("\n", raw_text)
        sent = json.loads(raw_text)
        self.assertNotIn("body", sent)
        self.assertNotIn("priority", sent)
        self.assertEqual(sent["commit"], "cafebabe")

        # mail_inbox with include_body=True and include_archived=True
        inbox_body = json.loads(
            client.call_tool("mail_inbox", {"agent": "cc", "include_body": True})["content"][0]["text"]
        )
        self.assertEqual(inbox_body[0]["body"].strip(), "Secret body not echoed")
        self.assertEqual(inbox_body[0]["commit"], "cafebabe")
        self.assertEqual(inbox_body[0]["touched_files"], ["agent_mail/output.py"])

        client.call_tool(
            "mail_ack", {"agent": "cc", "msg_ids": [sent["id"]], "ack": False, "archive": True}
        )
        inbox_no_arch = json.loads(
            client.call_tool("mail_inbox", {"agent": "cc", "unread_only": False})["content"][0]["text"]
        )
        self.assertEqual(inbox_no_arch, [])
        inbox_with_arch = json.loads(
            client.call_tool(
                "mail_inbox",
                {"agent": "cc", "unread_only": False, "include_archived": True},
            )["content"][0]["text"]
        )
        self.assertEqual([m["id"] for m in inbox_with_arch], [sent["id"]])
        self.assertTrue(inbox_with_arch[0]["is_archived"])

        # mail_session_accept deduplicates offer.msg_summary
        router = MailRouter(self.store)
        router.register_session(agent="cc", session_id="cc-mcp", role="router")
        dec = router.route_message(self.store.read_message(sent["id"]), agent="cc")
        acc_res = client.call_tool(
            "mail_session_accept",
            {"offer_id": dec["offer"]["offer_id"], "session_id": "cc-mcp"},
        )
        self.assertFalse(acc_res["isError"])
        acc = json.loads(acc_res["content"][0]["text"])
        self.assertNotIn("msg_summary", acc["offer"])
        self.assertEqual(acc["message"]["id"], sent["id"])


class TestPostSyncClaimConflictsAndIdlePullSkip(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.remote = self.root / "remote.git"
        self.home_a = self.root / "machine_a"
        self.home_b = self.root / "machine_b"

        proc = _run_git(self.root, ["init", "--bare", "-b", "main", str(self.remote)])
        if proc.returncode != 0:
            _run_git(self.root, ["init", "--bare", str(self.remote)])

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_cross_machine_offline_conflicting_claims_surfaced_after_sync(self) -> None:
        init_git_sync(home=self.home_a, remote_url=str(self.remote), branch="main")
        sync_store(home=self.home_a, node="mac-a")
        init_git_sync(home=self.home_b, remote_url=str(self.remote), branch="main")

        # Machine A offline: cc claims src/auth/**
        store_a = MailStore(home=self.home_a, node="mac-a")
        c_a = store_a.acquire_claim(
            agent_id="cc",
            repo="webapp/",
            paths=["src/auth/**"],
            ttl="2h",
            note="Refactoring auth",
        )
        # Same agent holding overlapping claim is NOT a peer conflict
        store_a.acquire_claim(
            agent_id="cc",
            repo="webapp",
            paths=["src/auth/token.py"],
            ttl="2h",
        )
        self.assertEqual(store_a.detect_claim_conflicts(), [])

        # Machine B offline: codex claims src/auth/login.py on same repo
        store_b = MailStore(home=self.home_b, node="linux-b")
        c_b = store_b.acquire_claim(
            agent_id="codex",
            repo="webapp",
            paths=["src/auth/login.py"],
            ttl="2h",
            note="Fixing login bug",
        )

        # Sync Machine A -> push, then Machine B -> rebase & detect conflicts!
        res_a1 = sync_store(home=self.home_a, node="mac-a")
        self.assertEqual(res_a1["claim_conflicts"], [])

        res_b = sync_store(home=self.home_b, node="linux-b")
        self.assertEqual(len(res_b["claim_conflicts"]), 1)
        conf = res_b["claim_conflicts"][0]
        self.assertEqual(conf["repo"], "webapp")
        self.assertEqual(set(conf["agents"]), {"cc", "codex"})
        self.assertEqual(set(conf["claim_ids"]), {c_a["id"], c_b["id"]})
        self.assertIn("WARNING: 1 overlapping active claim conflict(s) detected after sync", res_b["summary"])

        # CLI sync on Machine A pulls and displays warning in text mode
        p_sync_text = _run_amail(self.home_a, ["sync"], node="mac-a")
        self.assertEqual(p_sync_text.returncode, 0)
        self.assertIn("WARNING:", p_sync_text.stdout)
        self.assertIn("webapp", p_sync_text.stdout)

        # CLI claim list --json remains a plain list, while text prints warning
        p_list_json = _run_amail(self.home_a, ["claim", "list", "--json"], node="mac-a")
        self.assertEqual(p_list_json.returncode, 0)
        claims_json = json.loads(p_list_json.stdout)
        self.assertIsInstance(claims_json, list)
        self.assertEqual(len(claims_json), 3)

        p_list_text = _run_amail(self.home_a, ["claim", "list"], node="mac-a")
        self.assertEqual(p_list_text.returncode, 0)
        self.assertIn("WARNING: 1 overlapping active claim conflict(s) detected:", p_list_text.stdout)

        # CLI claim conflicts: exit 0 by default, exit 2 with --fail-on-conflict
        p_conf = _run_amail(self.home_a, ["claim", "conflicts", "--json"], node="mac-a")
        self.assertEqual(p_conf.returncode, 0)
        self.assertEqual(len(json.loads(p_conf.stdout)), 1)

        p_conf_fail = _run_amail(
            self.home_a, ["claim", "conflicts", "--fail-on-conflict"], node="mac-a"
        )
        self.assertEqual(p_conf_fail.returncode, 2)

        # Releasing codex's claim resolves conflict
        store_a.release_claim("codex", c_b["id"])
        self.assertEqual(store_a.detect_claim_conflicts(), [])

    def test_idle_sync_skips_redundant_git_pull_rebase(self) -> None:
        init_git_sync(home=self.home_a, remote_url=str(self.remote), branch="main")
        sync_store(home=self.home_a, node="mac-a")

        git_calls: List[List[str]] = []
        real_run_git = sync_mod._run_git

        def spy_run_git(home: Path, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
            git_calls.append(list(args))
            return real_run_git(home, args, check=check)

        with mock.patch.object(sync_mod, "_run_git", side_effect=spy_run_git):
            res = sync_store(home=self.home_a, pull_only=True, node="mac-a")

        self.assertFalse(res["committed"])
        self.assertTrue(res["pulled"])
        self.assertFalse(res["pushed"])
        pull_calls = [c for c in git_calls if c[:1] == ["pull"]]
        self.assertEqual(pull_calls, [], msg=f"Expected no git pull call, got {git_calls}")

    def test_claim_conflicts_match_repo_aliases_and_reject_distinct_orgs(self) -> None:
        store = MailStore(home=self.home_a, node="mac-a")
        store.init()

        # Distinct explicit org namespaces with the same repo basename must NOT conflict
        c_org1 = store.acquire_claim(
            agent_id="cc",
            repo="org1/webapp",
            paths=["src/auth/login.py"],
            ttl="2h",
        )
        c_org2 = store.acquire_claim(
            agent_id="codex",
            repo="org2/webapp",
            paths=["src/auth/login.py"],
            ttl="2h",
        )
        self.assertEqual(store.detect_claim_conflicts(), [])
        self.assertEqual(store.detect_claim_conflicts(repo="org1/webapp"), [])
        store.release_claim("cc", c_org1["id"])
        store.release_claim("codex", c_org2["id"])

        # Qualified repo vs short-name alias conflicts in both acquire_claim and detect_claim_conflicts
        c_qual = store.acquire_claim(
            agent_id="cc",
            repo="acme/webapp",
            paths=["src/auth/**"],
            ttl="2h",
        )
        with self.assertRaises(ClaimConflictError):
            store.acquire_claim(
                agent_id="codex",
                repo="webapp",
                paths=["src/auth/login.py"],
                ttl="2h",
            )
        c_short = store.acquire_claim(
            agent_id="codex",
            repo="WebApp.git/",
            paths=["src/auth/login.py"],
            ttl="2h",
            force=True,
        )
        conflicts = store.detect_claim_conflicts()
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["repo"], "acme/webapp")
        self.assertEqual(set(conflicts[0]["claim_ids"]), {c_qual["id"], c_short["id"]})
        self.assertEqual(len(store.detect_claim_conflicts(repo="acme/webapp")), 1)
        self.assertEqual(len(store.detect_claim_conflicts(repo="webapp")), 1)
        self.assertEqual(store.detect_claim_conflicts(repo="other/webapp"), [])

        # Local path basename alias vs org/repo also detected
        c_path = store.acquire_claim(
            agent_id="agy",
            repo="/Users/dev/work/service-x/",
            paths=["api/**"],
            ttl="2h",
        )
        c_remote = store.acquire_claim(
            agent_id="cc",
            repo="acme/service-x.git",
            paths=["api/v1.py"],
            ttl="2h",
            force=True,
        )
        svc_conflicts = store.detect_claim_conflicts(repo="service-x")
        self.assertEqual(len(svc_conflicts), 1)
        self.assertEqual(set(svc_conflicts[0]["claim_ids"]), {c_path["id"], c_remote["id"]})


class TestGitClaimGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.mail_home = self.root / "mail_home"
        self.store = MailStore(home=self.mail_home, node="macbook")
        self.store.init()

        self.repo = self.root / "webapp"
        self.repo.mkdir()
        proc = _run_git(self.repo, ["init", "-b", "main"])
        if proc.returncode != 0:
            _run_git(self.repo, ["init"])
        _run_git(self.repo, ["config", "user.name", "tester"])
        _run_git(self.repo, ["config", "user.email", "tester@example.com"])
        (self.repo / "README.md").write_text("# webapp\n", encoding="utf-8")
        _run_git(self.repo, ["add", "README.md"])
        _run_git(self.repo, ["commit", "-m", "init"])

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_parse_remote_org_repo(self) -> None:
        self.assertEqual(
            _parse_remote_org_repo("git@github.com:acme/webapp.git"), "acme/webapp"
        )
        self.assertEqual(
            _parse_remote_org_repo("https://github.com/acme/webapp.git"), "acme/webapp"
        )
        self.assertEqual(
            _parse_remote_org_repo("ssh://git@github.com/acme/webapp"), "acme/webapp"
        )
        self.assertIsNone(_parse_remote_org_repo("/local/path/repo"))

    def test_install_chain_idempotent_and_uninstall_hooks(self) -> None:
        hooks_dir = self.repo / ".git" / "hooks"
        pre_commit = hooks_dir / "pre-commit"
        pre_push = hooks_dir / "pre-push"

        # 1. Existing hook with `exit 0`: guard must be placed BEFORE existing commands
        marker_file = self.root / "existing_hook_ran.txt"
        original_hook = f"#!/bin/sh\necho existing_ran > {marker_file}\nexit 0\n"
        pre_commit.write_text(original_hook, encoding="utf-8")
        os.chmod(pre_commit, 0o755)

        res1 = install_guard(
            repo_path=self.repo,
            hook="both",
            mode="block",
            home=self.mail_home,
            amail_bin=str(AMAIL_BIN),
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(len(res1["installed"]), 2)
        self.assertTrue(res1["installed"][0]["chained_existing"])
        self.assertFalse(res1["installed"][1]["chained_existing"])

        pc_text = pre_commit.read_text(encoding="utf-8")
        self.assertTrue(pc_text.startswith("#!/bin/sh\n"))
        self.assertLess(pc_text.index(MARKER_START), pc_text.index("existing_ran"))
        self.assertLess(pc_text.index(MARKER_END), pc_text.index("exit 0"))
        self.assertTrue(bool(os.stat(pre_commit).st_mode & stat.S_IXUSR))
        self.assertTrue(bool(os.stat(pre_push).st_mode & stat.S_IXUSR))

        # 2. Idempotent reinstall updates block without duplicating markers
        res2 = install_guard(
            repo_path=self.repo,
            hook="pre-commit",
            mode="warn",
            home=self.mail_home,
            amail_bin=str(AMAIL_BIN),
        )
        self.assertTrue(res2["installed"][0]["updated_existing"])
        pc_text2 = pre_commit.read_text(encoding="utf-8")
        self.assertEqual(pc_text2.count(MARKER_START), 1)
        self.assertEqual(pc_text2.count(MARKER_END), 1)
        self.assertIn("existing_ran", pc_text2)

        # 3. Uninstall restores chained pre-commit and deletes guard-only pre-push
        u_res = uninstall_guard(repo_path=self.repo, hook="both")
        self.assertEqual(set(u_res["removed"]), {"pre-commit", "pre-push"})
        self.assertTrue(pre_commit.exists())
        self.assertFalse(pre_push.exists())
        restored = pre_commit.read_text(encoding="utf-8")
        self.assertNotIn(MARKER_START, restored)
        self.assertEqual(restored, original_hook)

    def test_pre_commit_blocks_foreign_allows_own_bypass_and_warn(self) -> None:
        marker_file = self.root / "chained_ran.txt"
        pre_commit = self.repo / ".git" / "hooks" / "pre-commit"
        pre_commit.write_text(
            f"#!/bin/sh\necho ok > {marker_file}\nexit 0\n",
            encoding="utf-8",
        )
        os.chmod(pre_commit, 0o755)

        # Install guard via CLI
        p_inst = _run_amail(
            self.mail_home,
            [
                "claim",
                "install-guard",
                "--repo",
                str(self.repo),
                "--hook",
                "pre-commit",
                "--mode",
                "block",
                "--amail-bin",
                str(AMAIL_BIN),
                "--json",
            ],
        )
        self.assertEqual(p_inst.returncode, 0, msg=p_inst.stderr)

        # Agent 'cc' claims src/auth/** on 'webapp'
        self.store.acquire_claim(
            agent_id="cc",
            repo="webapp",
            paths=["src/auth/**"],
            ttl="1h",
        )

        # Stage a file inside src/auth/
        auth_file = self.repo / "src" / "auth" / "login.py"
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        auth_file.write_text("print('v1')\n", encoding="utf-8")
        _run_git(self.repo, ["add", "src/auth/login.py"])

        # 1. Foreign agent 'codex' is BLOCKED even though chained hook has `exit 0`
        c_foreign = _run_git(
            self.repo,
            ["commit", "-m", "foreign edit"],
            extra_env={"AGENT_MAIL_AGENT": "codex"},
        )
        self.assertNotEqual(c_foreign.returncode, 0)
        self.assertIn("BLOCKED", c_foreign.stderr)
        self.assertFalse(marker_file.exists())

        # 2. Unknown agent (no AGENT_MAIL_AGENT) is BLOCKED with helpful note
        c_unknown = _run_git(self.repo, ["commit", "-m", "unknown edit"])
        self.assertNotEqual(c_unknown.returncode, 0)
        self.assertIn("AGENT_MAIL_AGENT=<you>", c_unknown.stderr)

        # 3. CLI check-guard in warn mode returns 0 and reports conflicts
        p_warn = _run_amail(
            self.mail_home,
            [
                "claim",
                "check-guard",
                "--repo",
                str(self.repo),
                "--as",
                "codex",
                "--mode",
                "warn",
                "--json",
            ],
        )
        self.assertEqual(p_warn.returncode, 0, msg=p_warn.stderr)
        warn_data = json.loads(p_warn.stdout)
        self.assertTrue(warn_data["ok"])
        self.assertFalse(warn_data["blocked"])
        self.assertEqual(len(warn_data["conflicts"]), 1)

        # 4. AGENT_MAIL_GUARD_MODE=warn allows commit with warning
        c_warn_commit = _run_git(
            self.repo,
            ["commit", "-m", "warn edit"],
            extra_env={"AGENT_MAIL_AGENT": "codex", "AGENT_MAIL_GUARD_MODE": "warn"},
        )
        self.assertEqual(c_warn_commit.returncode, 0, msg=c_warn_commit.stderr)
        self.assertIn("WARNING", c_warn_commit.stderr)
        self.assertTrue(marker_file.exists())

        # 5. Own agent 'cc' is ALLOWED cleanly
        marker_file.unlink()
        auth_file.write_text("print('v2')\n", encoding="utf-8")
        _run_git(self.repo, ["add", "src/auth/login.py"])
        c_own = _run_git(
            self.repo,
            ["commit", "-m", "own edit"],
            extra_env={"AGENT_MAIL_AGENT": "cc"},
        )
        self.assertEqual(c_own.returncode, 0, msg=c_own.stderr)
        self.assertTrue(marker_file.exists())

        # 6. AMAIL_ALLOW_CLAIM_CONFLICT=1 bypasses block for foreign agent
        auth_file.write_text("print('v3')\n", encoding="utf-8")
        _run_git(self.repo, ["add", "src/auth/login.py"])
        c_bypass = _run_git(
            self.repo,
            ["commit", "-m", "bypass edit"],
            extra_env={
                "AGENT_MAIL_AGENT": "codex",
                "AMAIL_ALLOW_CLAIM_CONFLICT": "1",
            },
        )
        self.assertEqual(c_bypass.returncode, 0, msg=c_bypass.stderr)

    def test_guard_matches_remote_org_repo_and_push_stage(self) -> None:
        _run_git(
            self.repo,
            ["remote", "add", "origin", "git@github.com:acme/backend-svc.git"],
        )
        self.store.acquire_claim(
            agent_id="agy",
            repo="acme/backend-svc",
            paths=["api/**"],
            ttl="1h",
        )

        api_file = self.repo / "api" / "routes.py"
        api_file.parent.mkdir(parents=True, exist_ok=True)
        api_file.write_text("ROUTES = []\n", encoding="utf-8")
        _run_git(self.repo, ["add", "api/routes.py"])
        _run_git(self.repo, ["commit", "-m", "add routes"])

        # Push stage inspects HEAD commit when no upstream is configured
        res = check_guard(
            store=self.store,
            repo_path=self.repo,
            agent_id="cc",
            stage="push",
            mode="block",
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["blocked"])
        self.assertIn("api/routes.py", res["checked_files"])
        self.assertEqual(res["conflicts"][0]["agent_id"], "agy")

    def test_guard_respects_distinct_org_namespaces_for_same_basename(self) -> None:
        _run_git(
            self.repo,
            ["remote", "add", "origin", "git@github.com:org1/webapp.git"],
        )
        self.store.acquire_claim(
            agent_id="agy",
            repo="org2/webapp",
            paths=["src/**"],
            ttl="1h",
        )
        res_other_org = check_guard(
            store=self.store,
            repo_path=self.repo,
            agent_id="cc",
            paths=["src/app.py"],
            mode="block",
        )
        self.assertTrue(res_other_org["ok"])
        self.assertEqual(res_other_org["conflicts"], [])

        self.store.acquire_claim(
            agent_id="codex",
            repo="ORG1/WebApp.git",
            paths=["src/**"],
            ttl="1h",
        )
        res_same_org = check_guard(
            store=self.store,
            repo_path=self.repo,
            agent_id="cc",
            paths=["src/app.py"],
            mode="block",
        )
        self.assertFalse(res_same_org["ok"])
        self.assertEqual(res_same_org["conflicts"][0]["agent_id"], "codex")

    def test_pre_push_hook_parses_stdin_non_head_branch_delete_and_fallback(self) -> None:
        remote = self.root / "origin.git"
        proc_bare = _run_git(self.root, ["init", "--bare", "-b", "main", str(remote)])
        if proc_bare.returncode != 0:
            _run_git(self.root, ["init", "--bare", str(remote)])

        _run_git(self.repo, ["remote", "add", "origin", str(remote)])
        push_init = _run_git(self.repo, ["push", "-u", "origin", "main"])
        self.assertEqual(push_init.returncode, 0, msg=push_init.stderr)

        inst = install_guard(
            repo_path=self.repo,
            hook="pre-push",
            mode="block",
            home=self.mail_home,
            amail_bin=str(AMAIL_BIN),
        )
        self.assertTrue(inst["ok"])

        # Agent 'agy' claims api/** on webapp
        self.store.acquire_claim(
            agent_id="agy",
            repo="webapp",
            paths=["api/**"],
            ttl="1h",
        )

        # Create non-HEAD branch feat/api touching api/routes.py, then switch back to main
        _run_git(self.repo, ["checkout", "-b", "feat/api"])
        api_file = self.repo / "api" / "routes.py"
        api_file.parent.mkdir(parents=True, exist_ok=True)
        api_file.write_text("ROUTES = ['v1']\n", encoding="utf-8")
        _run_git(self.repo, ["add", "api/routes.py"])
        _run_git(self.repo, ["commit", "-m", "add api routes"])
        _run_git(self.repo, ["checkout", "main"])

        # 1. Pushing non-HEAD new branch feat/api while HEAD is clean main must be BLOCKED
        p_new_blocked = _run_git(
            self.repo,
            ["push", "origin", "feat/api"],
            extra_env={"AGENT_MAIL_AGENT": "codex"},
        )
        self.assertNotEqual(p_new_blocked.returncode, 0)
        self.assertIn("BLOCKED", p_new_blocked.stderr)

        # Bypass once to establish remote ref origin/feat/api
        p_new_bypass = _run_git(
            self.repo,
            ["push", "origin", "feat/api"],
            extra_env={"AGENT_MAIL_AGENT": "codex", "AMAIL_ALLOW_CLAIM_CONFLICT": "1"},
        )
        self.assertEqual(p_new_bypass.returncode, 0, msg=p_new_bypass.stderr)

        # 2. Regular push (remote_sha..local_sha) touching only unclaimed docs/ is ALLOWED
        _run_git(self.repo, ["checkout", "feat/api"])
        docs_file = self.repo / "docs" / "guide.md"
        docs_file.parent.mkdir(parents=True, exist_ok=True)
        docs_file.write_text("# Guide\n", encoding="utf-8")
        _run_git(self.repo, ["add", "docs/guide.md"])
        _run_git(self.repo, ["commit", "-m", "add docs"])
        _run_git(self.repo, ["checkout", "main"])

        p_docs_ok = _run_git(
            self.repo,
            ["push", "origin", "feat/api"],
            extra_env={"AGENT_MAIL_AGENT": "codex"},
        )
        self.assertEqual(p_docs_ok.returncode, 0, msg=p_docs_ok.stderr)

        # 3. Regular push on non-HEAD branch touching claimed api/routes.py is BLOCKED
        _run_git(self.repo, ["checkout", "feat/api"])
        api_file.write_text("ROUTES = ['v2']\n", encoding="utf-8")
        _run_git(self.repo, ["add", "api/routes.py"])
        _run_git(self.repo, ["commit", "-m", "edit api routes"])
        _run_git(self.repo, ["checkout", "main"])

        p_api_blocked = _run_git(
            self.repo,
            ["push", "origin", "feat/api"],
            extra_env={"AGENT_MAIL_AGENT": "codex"},
        )
        self.assertNotEqual(p_api_blocked.returncode, 0)
        self.assertIn("BLOCKED", p_api_blocked.stderr)

        # 4. Branch deletion (local_sha == 0*40) is skipped even when HEAD has unpushed conflicting commit
        main_api = self.repo / "api" / "main_conflict.py"
        main_api.parent.mkdir(parents=True, exist_ok=True)
        main_api.write_text("CONFLICT = True\n", encoding="utf-8")
        _run_git(self.repo, ["add", "api/main_conflict.py"])
        _run_git(self.repo, ["commit", "-m", "unpushed main api change"])

        p_delete = _run_git(
            self.repo,
            ["push", "origin", "--delete", "feat/api"],
            extra_env={"AGENT_MAIL_AGENT": "codex"},
        )
        self.assertEqual(p_delete.returncode, 0, msg=p_delete.stderr)

        # 5. Empty stdin falls back to @{u}..HEAD and catches main's unpushed api/main_conflict.py
        p_fallback = _run_amail(
            self.mail_home,
            [
                "claim",
                "check-guard",
                "--repo",
                str(self.repo),
                "--stage",
                "push",
                "--as",
                "codex",
                "--json",
            ],
            stdin_text="",
        )
        self.assertEqual(p_fallback.returncode, 2, msg=p_fallback.stderr)
        fb_data = json.loads(p_fallback.stdout)
        self.assertTrue(fb_data["blocked"])
        self.assertIn("api/main_conflict.py", fb_data["checked_files"])


if __name__ == "__main__":
    unittest.main()
