"""Tests for user-editable natural-language approval and reply policy."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from agent_mail import reply_policy as rp, team_desktop as bridge
from agent_mail.store import MailStore
from agent_mail.web import create_server

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_PATH = REPO_ROOT / "skills" / "agent-mail" / "scripts" / "agy_autopilot_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("agy_autopilot_gate_rp_test", GATE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class ReplyPolicyTests(unittest.TestCase):
    def test_default_policy_has_four_consensus_guardrails_and_examples(self):
        self.assertIn("仅以下 4 类必须进人工审批", rp.DEFAULT_POLICY)
        self.assertIn("单一数据仓关联的信息不得泄露到另一个数据仓，也不得泄露到公网", rp.DEFAULT_POLICY)
        self.assertIn("本机隐私", rp.DEFAULT_POLICY)
        self.assertIn("仅拟稿 / 只读", rp.DEFAULT_POLICY)
        self.assertIn("验签失败", rp.DEFAULT_POLICY)
        self.assertIn("审 PR", rp.DEFAULT_POLICY)
        self.assertIn("policies/<repo>.md", rp.DEFAULT_POLICY)
        self.assertNotIn("外部来信默认只读", rp.DEFAULT_POLICY)
        self.assertNotIn("禁止 git push", rp.DEFAULT_POLICY)
        self.assertNotIn("禁止审 PR", rp.DEFAULT_POLICY)

    def test_custom_policy_overrides_default_via_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom_path = Path(tmp) / ".config" / "agent-mail" / "reply_policy.md"
            custom_path.parent.mkdir(parents=True, exist_ok=True)
            custom_text = "允许自动审 PR 并在 feature 分支自动 git push；其余仅对本机隐私设卡。"
            custom_path.write_text(custom_text + "\n", encoding="utf-8")
            with patch.dict(os.environ, {"HOME": tmp}):
                self.assertEqual(rp.policy_path(), custom_path)
                self.assertEqual(rp.load_policy(), custom_text)
                clause = rp.prompt_clause()
                self.assertIn(custom_text, clause)
                self.assertIn(str(custom_path), clause)

    def test_symlink_oversize_and_empty_fall_back_to_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            empty = base / "empty.md"
            empty.write_text("   \n\t  ", encoding="utf-8")
            self.assertEqual(rp.load_policy(empty), rp.DEFAULT_POLICY)

            oversize = base / "oversize.md"
            oversize.write_text("a" * (rp.MAX_POLICY_BYTES + 1), encoding="utf-8")
            self.assertEqual(rp.load_policy(oversize), rp.DEFAULT_POLICY)

            exact = base / "exact.md"
            exact_text = "b" * rp.MAX_POLICY_BYTES
            exact.write_text(exact_text, encoding="utf-8")
            self.assertEqual(rp.load_policy(exact), exact_text)

            real = base / "real.md"
            real.write_text("custom via symlink", encoding="utf-8")
            link = base / "link.md"
            link.symlink_to(real)
            self.assertEqual(rp.load_policy(link), rp.DEFAULT_POLICY)

            self.assertEqual(rp.load_policy(base / "missing.md"), rp.DEFAULT_POLICY)

    def test_per_project_policy_isolation_and_owner_repo_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / ".config" / "agent-mail"
            policies_dir = cfg_dir / "policies"
            policies_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "reply_policy.md").write_text("全局默认规则。", encoding="utf-8")
            (policies_dir / "agent_mail.md").write_text("允许自动合 dev 分支 PR。", encoding="utf-8")
            (policies_dir / "org__alpha.md").write_text("仅限 org/alpha 的专属规则。", encoding="utf-8")

            with patch.dict(os.environ, {"HOME": tmp}):
                matched = rp.load_policy(repo="agent_mail")
                self.assertIn("全局默认规则。", matched)
                self.assertIn("【项目 agent_mail 规则】", matched)
                self.assertIn("允许自动合 dev 分支 PR。", matched)
                self.assertNotIn("org/alpha", matched)

                # owner/name matches <owner>__<name>.md first, or falls back to <name>.md
                owner_matched = rp.load_policy(repo="org/alpha")
                self.assertIn("【项目 org/alpha 规则】", owner_matched)
                self.assertIn("仅限 org/alpha 的专属规则。", owner_matched)
                self.assertNotIn("允许自动合 dev 分支 PR。", owner_matched)

                fallback_name = rp.load_policy(repo="team/agent_mail")
                self.assertIn("【项目 team/agent_mail 规则】", fallback_name)
                self.assertIn("允许自动合 dev 分支 PR。", fallback_name)

                # Different repo does not leak any project policy
                other = rp.load_policy(repo="other_repo")
                self.assertEqual(other, "全局默认规则。")

    def test_per_project_policy_rejects_traversal_symlinks_and_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / ".config" / "agent-mail"
            policies_dir = cfg_dir / "policies"
            policies_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "reply_policy.md").write_text("全局规则。", encoding="utf-8")
            (cfg_dir / "secret.md").write_text("TOP SECRET", encoding="utf-8")

            real = cfg_dir / "real_proj.md"
            real.write_text("SYMLINKED PROJECT RULE", encoding="utf-8")
            (policies_dir / "symproj.md").symlink_to(real)

            (policies_dir / "bigproj.md").write_text("x" * (rp.MAX_PROJECT_POLICY_BYTES + 1), encoding="utf-8")

            with patch.dict(os.environ, {"HOME": tmp}):
                for unsafe in ("../secret", "/etc/passwd", "a/b/c", ".hidden", "foo\\bar", "symproj", "bigproj"):
                    loaded = rp.load_policy(repo=unsafe)
                    self.assertEqual(loaded, "全局规则。", f"unsafe repo leaked: {unsafe}")

    def test_prompt_builders_embed_custom_and_project_policy_when_enabled(self):
        gate = _load_gate()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / ".config" / "agent-mail"
            policies_dir = cfg_dir / "policies"
            policies_dir.mkdir(parents=True, exist_ok=True)
            custom_text = "允许自动审 PR 并在 feature 分支自动 git push。"
            proj_text = "仅 AgentMail 仓库允许自动执行测试并回信。"
            (cfg_dir / "reply_policy.md").write_text(custom_text, encoding="utf-8")
            (policies_dir / "agent_mail.md").write_text(proj_text, encoding="utf-8")

            msg = {
                "id": "M001",
                "thread_id": "T001",
                "from": "codex",
                "to": ["agy"],
                "subject": "PR review",
                "type": "review.request",
                "repo": "agent_mail",
            }
            proj = {"project_name": "AgentMail", "initiative_id": "am", "reason": "repo"}

            with patch.dict(os.environ, {"HOME": tmp}, clear=False):
                perm = bridge.reply_permission({"alias": "work"}, "agy@mac", "M001", repo="agent_mail")
                self.assertIn(custom_text, perm)
                self.assertIn(proj_text, perm)
                bcast = bridge.broadcast_prompt({"alias": "work"}, "agy@mac", "M001", repo="other")
                self.assertIn(custom_text, bcast)
                self.assertNotIn(proj_text, bcast)

                with patch.dict(os.environ, {"AGENT_MAIL_AGY_ALLOW_REPLIES": "0"}):
                    wp_ro = gate.build_worker_prompt(msg, "agy", tmp)
                    pp_ro = gate.build_project_prompt(msg, proj, "agy", tmp)
                    self.assertNotIn(custom_text, wp_ro)
                    self.assertNotIn(proj_text, wp_ro)
                    self.assertNotIn(custom_text, pp_ro)

                with patch.dict(os.environ, {"AGENT_MAIL_AGY_ALLOW_REPLIES": "1"}):
                    wp = gate.build_worker_prompt(msg, "agy", tmp)
                    pp = gate.build_project_prompt(msg, proj, "agy", tmp)
                    ap = gate.build_autopilot_prompt([msg], "agy", tmp)
                    for p in (wp, pp, ap):
                        self.assertIn(custom_text, p)
                        self.assertIn(proj_text, p)


class PolicyWebApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home_dir = Path(self._tmp.name)
        self.store = MailStore(self.home_dir / ".agent_mail")
        self.store.init()
        self.server = create_server(home=self.store.home, host="127.0.0.1", port=0, default_agent="human")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def _request(self, method: str, path: str, body=None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_get_save_reset_and_project_override(self):
        with patch.dict(os.environ, {"HOME": str(self.home_dir)}):
            # Initial GET returns default policy
            code, data = self._request("GET", "/api/policy")
            self.assertEqual(code, 200)
            self.assertEqual(data["global_policy"], rp.DEFAULT_POLICY)
            self.assertEqual(data["projects"], [])
            self.assertIn(rp.DEFAULT_POLICY, data["effective_prompt"])

            # POST without X-Amail: policy header is rejected (403)
            code, err = self._request("POST", "/api/policy", {"action": "save", "content": "x"})
            self.assertEqual(code, 403)
            self.assertIn("Local browser only", err.get("error", ""))

            # Save global policy
            code, saved = self._request(
                "POST",
                "/api/policy",
                {"action": "save", "content": "全局自定义：允许自动审 PR。"},
                headers={"X-Amail": "policy"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(saved["ok"])
            self.assertEqual(saved["global_policy"], "全局自定义：允许自动审 PR。")
            self.assertIn("全局自定义：允许自动审 PR。", saved["effective_prompt"])

            # Save per-project policy
            code, proj_saved = self._request(
                "POST",
                "/api/policy",
                {"action": "save", "repo": "agent_mail", "content": "允许 dev 分支自动 push。"},
                headers={"X-Amail": "policy"},
            )
            self.assertEqual(code, 200)
            self.assertIn("agent_mail", proj_saved["projects"])
            self.assertEqual(proj_saved["project_policy"], "允许 dev 分支自动 push。")
            self.assertIn("【项目 agent_mail 规则】", proj_saved["effective_prompt"])
            self.assertIn("允许 dev 分支自动 push。", proj_saved["effective_prompt"])

            # GET for another repo does not leak agent_mail project policy
            code, other = self._request("GET", "/api/policy?repo=dte")
            self.assertEqual(code, 200)
            self.assertEqual(other["project_policy"], "")
            self.assertNotIn("允许 dev 分支自动 push。", other["effective_prompt"])

            # Reset project policy removes override
            code, proj_reset = self._request(
                "POST",
                "/api/policy",
                {"action": "reset", "repo": "agent_mail"},
                headers={"X-Amail": "policy"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(proj_reset["project_policy"], "")
            self.assertNotIn("agent_mail", proj_reset["projects"])

            # Reset global policy restores DEFAULT_POLICY
            code, glob_reset = self._request(
                "POST",
                "/api/policy",
                {"action": "reset"},
                headers={"X-Amail": "policy"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(glob_reset["global_policy"], rp.DEFAULT_POLICY)

    def test_post_rejects_traversal_symlink_and_oversize(self):
        with patch.dict(os.environ, {"HOME": str(self.home_dir)}):
            # Path traversal rejected
            for bad in ("../secret", "/etc/passwd", ".hidden", "a/b/c"):
                code, _ = self._request(
                    "POST",
                    "/api/policy",
                    {"action": "save", "repo": bad, "content": "bad"},
                    headers={"X-Amail": "policy"},
                )
                self.assertEqual(code, 400, bad)

            # Oversize rejected (global >8192, project >4096)
            code, _ = self._request(
                "POST",
                "/api/policy",
                {"action": "save", "content": "a" * (rp.MAX_POLICY_BYTES + 1)},
                headers={"X-Amail": "policy"},
            )
            self.assertEqual(code, 400)

            code, _ = self._request(
                "POST",
                "/api/policy",
                {"action": "save", "repo": "agent_mail", "content": "b" * (rp.MAX_PROJECT_POLICY_BYTES + 1)},
                headers={"X-Amail": "policy"},
            )
            self.assertEqual(code, 400)

            # Symlink target rejected
            cfg_dir = self.home_dir / ".config" / "agent-mail"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            real = self.home_dir / "outside.md"
            real.write_text("outside", encoding="utf-8")
            (cfg_dir / "reply_policy.md").symlink_to(real)
            code, _ = self._request(
                "POST",
                "/api/policy",
                {"action": "save", "content": "overwrite"},
                headers={"X-Amail": "policy"},
            )
            self.assertEqual(code, 400)
            self.assertEqual(real.read_text(encoding="utf-8"), "outside")


if __name__ == "__main__":
    unittest.main()
