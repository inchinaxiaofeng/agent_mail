"""Tests for deterministic Initiative -> Antigravity Project routing."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_mail import project_router as pr
from agent_mail.desktop import Desktop
from agent_mail.store import MailStore

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "skills" / "agent-mail" / "scripts" / "agy_autopilot_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("agy_autopilot_gate_test_ref", GATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = _load_gate()


def _write_project_json(projects_dir: Path, pid: str, name: str, folder_uri: str, *, sidecar: bool = False) -> None:
    payload = {
        "id": pid,
        "name": name,
        "projectResources": {"resources": [{"folderUri": folder_uri}]} if folder_uri else {"resources": []},
    }
    if sidecar:
        payload["sidecar"] = {"sidecarId": name}
    (projects_dir / f"{pid}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _make_fixture_registry(root: Path) -> tuple[Path, Path]:
    projects_dir = root / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    _write_project_json(
        projects_dir,
        "e45a21a6-7766-4ea4-98da-716e8fcb98fe",
        "DE-代码",
        "file:///Users/marinus/Lab/AgyProjects/DE-%E4%BB%A3%E7%A0%81",
    )
    _write_project_json(
        projects_dir,
        "9eb1f3d1-da92-4c98-aa96-6c1afc5d9bcb",
        "DE-文档",
        "file:///Users/marinus/Lab/AgyProjects/DE-%E6%96%87%E6%A1%A3",
    )
    _write_project_json(
        projects_dir,
        "9d69ae29-c162-40ca-9c6f-55b6ab511394",
        "前沿探索-PPTB",
        "file:///Users/marinus/Lab/AgyProjects/%E5%89%8D%E6%B2%BF%E6%8E%A2%E7%B4%A2-PPTB",
    )
    _write_project_json(
        projects_dir,
        "dd1f3f9e-a775-4934-93dd-0b9a40e97649",
        "前沿探索-研究",
        "file:///Users/marinus/Lab/AgyProjects/%E5%89%8D%E6%B2%BF%E6%8E%A2%E7%B4%A2-%E7%A0%94%E7%A9%B6",
    )
    _write_project_json(
        projects_dir,
        "5b6dc52c-2f44-456d-a5f6-51c8fd7c00d7",
        "AgentMail",
        "file:///Users/marinus/Lab/AgyProjects/AgentMail",
    )
    # Sidecar project sharing the exact same folderUri must be ignored!
    _write_project_json(
        projects_dir,
        "ff3ba830-fdec-4157-abac-5a70de6f6fbc",
        "agent-mail-agy-autopilot",
        "file:///Users/marinus/Lab/AgyProjects/AgentMail",
        sidecar=True,
    )

    registry = {
        "schema_version": 1,
        "lab_root": "/Users/marinus/Lab",
        "dev_root": "/Users/marinus/Dev",
        "dev_duplicates": [
            {
                "path": "/Users/marinus/Dev/ppt_benchmark-merge",
                "canonical_id": "explore-pptb",
            }
        ],
        "initiatives": [
            {
                "id": "agent-mail",
                "name": "AgentMail",
                "owner": "shared",
                "canonical_workdir": "/Users/marinus/Lab/agent_mail",
                "agy_project_dir": "/Users/marinus/Lab/AgyProjects/AgentMail",
                "lab_dirs": ["agent_mail"],
                "artifact_dirs": [],
                "repos": [{"path": "/Users/marinus/Lab/agent_mail"}],
                "amail_plan_id": None,
            },
            {
                "id": "de-code",
                "name": "DE-代码",
                "owner": "shared",
                "canonical_workdir": "/Users/marinus/Dev/bach",
                "agy_project_dir": "/Users/marinus/Lab/AgyProjects/DE-代码",
                "lab_dirs": ["dte-ecc-on-1221", "dte-lint-width"],
                "artifact_dirs": ["agy_bach"],
                "repos": [{"path": "/Users/marinus/Dev/bach"}],
                "amail_plan_id": None,
            },
            {
                "id": "de-docs",
                "name": "DE-文档",
                "owner": "shared",
                "canonical_workdir": "/Users/marinus/Lab/dte-doc-sync-1221",
                "agy_project_dir": "/Users/marinus/Lab/AgyProjects/DE-文档",
                "lab_dirs": ["dte-doc-sync-1221"],
                "artifact_dirs": ["dte-doc-sync-1221"],
                "repos": [],
                "amail_plan_id": None,
            },
            {
                "id": "explore-research",
                "name": "前沿探索-研究",
                "owner": "shared",
                "canonical_workdir": "/Users/marinus/Note/Base/Perfect Pitch Tech AI/前沿探索部",
                "agy_project_dir": "/Users/marinus/Lab/AgyProjects/前沿探索-研究",
                "lab_dirs": ["happa"],
                "artifact_dirs": [],
                "repos": [{"path": "/Users/marinus/Lab/happa/HAPPA"}],
                "amail_plan_id": "ppa-handoff-1215",
            },
            {
                "id": "explore-pptb",
                "name": "前沿探索-PPTB",
                "owner": "shared",
                "canonical_workdir": "/Users/marinus/Dev/ppt_benchmark",
                "agy_project_dir": "/Users/marinus/Lab/AgyProjects/前沿探索-PPTB",
                "lab_dirs": [],
                "artifact_dirs": ["/Users/marinus/Dev/happa-bridge"],
                "repos": [{"path": "/Users/marinus/Dev/ppt_benchmark"}],
                "amail_plan_id": "ppa-handoff-1215",
            },
            {
                "id": "explore-external-coop",
                "name": "前沿探索-对外合作",
                "owner": "codex",
                "canonical_workdir": "/Users/marinus/Lab/CodexProjects/前沿探索-对外合作",
                "codex_project_dir": "/Users/marinus/Lab/CodexProjects/前沿探索-对外合作",
                "agy_project_dir": None,
                "lab_dirs": [],
                "artifact_dirs": [],
                "repos": [],
                "amail_plan_id": None,
            },
            {
                "id": "bridge",
                "name": "Bridge",
                "owner": "codex",
                "canonical_workdir": "/Users/marinus/Lab/CodexProjects/Bridge",
                "codex_project_dir": "/Users/marinus/Lab/CodexProjects/Bridge",
                "agy_project_dir": None,
                "lab_dirs": [],
                "artifact_dirs": [],
                "repos": [],
                "amail_plan_id": None,
            },
        ],
    }
    reg_path = root / "registry.json"
    reg_path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
    return reg_path, projects_dir


class ProjectRouterUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.reg_path, self.projects_dir = _make_fixture_registry(self.root)
        self.index = pr.load_project_index(self.reg_path, self.projects_dir)

    def test_sidecar_project_never_selected(self) -> None:
        res = pr.resolve_project(
            {"repo": "/Users/marinus/Lab/agent_mail", "subject": "Router fix"},
            self.index,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["project_id"], "5b6dc52c-2f44-456d-a5f6-51c8fd7c00d7")
        self.assertNotIn(res["project_id"], pr.SIDECAR_PROJECT_IDS)

    def test_repo_hits_de_code_and_explore_pptb(self) -> None:
        r_de = pr.resolve_project(
            {"repo": "/Users/marinus/Dev/bach", "subject": "Check ECC RTL"},
            self.index,
        )
        self.assertIsNotNone(r_de)
        self.assertEqual(r_de["initiative_id"], "de-code")
        self.assertEqual(r_de["project_id"], "e45a21a6-7766-4ea4-98da-716e8fcb98fe")
        self.assertEqual(r_de["reason"], "repo_path")

        r_de_bn = pr.resolve_project(
            {"repo": "bach", "subject": "Check RTL"},
            self.index,
        )
        self.assertIsNotNone(r_de_bn)
        self.assertEqual(r_de_bn["project_id"], "e45a21a6-7766-4ea4-98da-716e8fcb98fe")
        self.assertEqual(r_de_bn["reason"], "repo_name")

        r_pptb = pr.resolve_project(
            {"repo": "/Users/marinus/Dev/ppt_benchmark", "subject": "Score regression"},
            self.index,
        )
        self.assertIsNotNone(r_pptb)
        self.assertEqual(r_pptb["initiative_id"], "explore-pptb")
        self.assertEqual(r_pptb["project_id"], "9d69ae29-c162-40ca-9c6f-55b6ab511394")
        self.assertEqual(r_pptb["reason"], "repo_path")

        # Duplicate dev copy resolves to canonical explore-pptb
        r_dup = pr.resolve_project(
            {"repo": "/Users/marinus/Dev/ppt_benchmark-merge", "subject": "Merge check"},
            self.index,
        )
        self.assertIsNotNone(r_dup)
        self.assertEqual(r_dup["project_id"], "9d69ae29-c162-40ca-9c6f-55b6ab511394")

    def test_touched_files_hits_de_docs(self) -> None:
        r_rel = pr.resolve_project(
            {
                "subject": "Sync doc",
                "touched_files": ["dte-doc-sync-1221/dte_mas.md"],
            },
            self.index,
        )
        self.assertIsNotNone(r_rel)
        self.assertEqual(r_rel["initiative_id"], "de-docs")
        self.assertEqual(r_rel["project_id"], "9eb1f3d1-da92-4c98-aa96-6c1afc5d9bcb")
        self.assertEqual(r_rel["reason"], "touched_files")

        r_abs = pr.resolve_project(
            {
                "subject": "Sync doc",
                "touched_files": ["/Users/marinus/Lab/dte-doc-sync-1221/reg_table.md"],
            },
            self.index,
        )
        self.assertIsNotNone(r_abs)
        self.assertEqual(r_abs["project_id"], "9eb1f3d1-da92-4c98-aa96-6c1afc5d9bcb")

    def test_shared_plan_id_requires_disambiguation(self) -> None:
        # Both explore-research and explore-pptb share ppa-handoff-1215
        r_ambig = pr.resolve_project(
            {"plan_id": "ppa-handoff-1215", "subject": "Status update"},
            self.index,
        )
        self.assertIsNone(r_ambig)

        r_pptb = pr.resolve_project(
            {
                "plan_id": "ppa-handoff-1215",
                "repo": "/Users/marinus/Dev/ppt_benchmark",
                "subject": "Status update",
            },
            self.index,
        )
        self.assertIsNotNone(r_pptb)
        self.assertEqual(r_pptb["project_id"], "9d69ae29-c162-40ca-9c6f-55b6ab511394")
        self.assertEqual(r_pptb["reason"], "plan_id+repo_path")

        r_res = pr.resolve_project(
            {
                "plan_id": "ppa-handoff-1215",
                "repo": "/Users/marinus/Lab/happa/HAPPA",
                "subject": "Status update",
            },
            self.index,
        )
        self.assertIsNotNone(r_res)
        self.assertEqual(r_res["project_id"], "dd1f3f9e-a775-4934-93dd-0b9a40e97649")
        self.assertEqual(r_res["reason"], "plan_id+repo_path")

    def test_codex_only_initiatives_return_none(self) -> None:
        self.assertIsNone(
            pr.resolve_project(
                {
                    "repo": "/Users/marinus/Lab/CodexProjects/前沿探索-对外合作",
                    "subject": "Partner handoff",
                },
                self.index,
            )
        )
        self.assertIsNone(
            pr.resolve_project(
                {"subject": "explore-external-coop review", "body": "partner package"},
                self.index,
            )
        )
        self.assertIsNone(
            pr.resolve_project(
                {
                    "repo": "/Users/marinus/Lab/CodexProjects/Bridge",
                    "subject": "Bridge status",
                },
                self.index,
            )
        )
        self.assertIsNone(
            pr.resolve_project(
                {"subject": "Bridge relay update", "body": "check bridge"},
                self.index,
            )
        )

    def test_ambiguous_or_unrelated_messages_return_none(self) -> None:
        # Mentions both DE-代码 and DE-文档 -> ambiguous -> None
        self.assertIsNone(
            pr.resolve_project(
                {"subject": "DE-代码 与 DE-文档 联调", "body": "请核对"},
                self.index,
            )
        )
        # Unrelated topic -> None
        self.assertIsNone(
            pr.resolve_project(
                {"subject": "Lunch plan", "body": "Where should we eat?"},
                self.index,
            )
        )

    def test_create_conversation_payload_and_http_call(self) -> None:
        payload = pr.build_create_conversation_payload(
            "e45a21a6-7766-4ea4-98da-716e8fcb98fe",
            "Check DTE ECC",
            title="[DE-代码] Check DTE ECC",
            model="flash",
        )
        self.assertEqual(payload["projectId"], "e45a21a6-7766-4ea4-98da-716e8fcb98fe")
        self.assertNotEqual(payload["projectId"], "ff3ba830-fdec-4157-abac-5a70de6f6fbc")
        self.assertEqual(payload["title"], "[DE-代码] Check DTE ECC")
        self.assertEqual(payload["model"], "flash")
        self.assertEqual(payload["tags"], ["agent-mail", "autopilot"])
        self.assertEqual(payload["prompt"], [{"text": "Check DTE ECC"}])

        # Refuses sidecar project ID
        with self.assertRaises(ValueError):
            pr.build_create_conversation_payload(
                "ff3ba830-fdec-4157-abac-5a70de6f6fbc", "Should fail"
            )

        # Verify HTTP POST request format to ConversationService/CreateConversation
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"conversation": {"id": "new-conv-123"}}).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return FakeResp()

        class FakeOpener:
            def open(self, req, timeout=None):
                return fake_urlopen(req, timeout=timeout)

        with patch("urllib.request.build_opener", return_value=FakeOpener()):
            res = pr.create_conversation_in_project(
                "9d69ae29-c162-40ca-9c6f-55b6ab511394",
                "Inspect PPTB",
                title="[前沿探索-PPTB] Inspect PPTB",
                ls_address="127.0.0.1:50755",
                csrf_token="tok-xyz",
                discover_hubs=False,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["conversation_id"], "new-conv-123")
        self.assertEqual(
            captured["url"],
            "http://127.0.0.1:50755/product.v1.ConversationService/CreateConversation",
        )
        self.assertEqual(captured["body"]["projectId"], "9d69ae29-c162-40ca-9c6f-55b6ab511394")
        self.assertEqual(captured["body"]["title"], "[前沿探索-PPTB] Inspect PPTB")
        self.assertEqual(captured["body"]["prompt"], [{"text": "Inspect PPTB"}])
        headers_lower = {k.lower(): v for k, v in captured["headers"].items()}
        self.assertEqual(headers_lower.get("connect-protocol-version"), "1")
        self.assertEqual(headers_lower.get("x-antigravity-csrf-token"), "tok-xyz")


class AutopilotGateProjectRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "mail_home"
        self.state_dir = self.root / "autopilot_state"
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        (self.home / "watch.local.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "agy": {
                            "consumer": "agy-sidecar",
                            "adapter": "agy-desktop",
                            "unmatched_policy": "spawn",
                            "allow_redispatch": True,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        self.reg_path, self.projects_dir = _make_fixture_registry(self.root)

    def _write_sessions(self) -> Path:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        path = self.state_dir / "sessions.json"
        path.write_text(
            json.dumps(
                {
                    "router": "8d7c3c4b-4adb-4277-b66e-bb19030c2b96",
                    "sessions": {
                        "8d7c3c4b-4adb-4277-b66e-bb19030c2b96": {
                            "project": "inbox",
                            "keywords": [],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_desktop_mode_routes_matched_project_to_new_conversation_and_unmatched_to_router(self) -> None:
        self._write_sessions()
        m_de = self.store.send_message(
            "codex",
            "agy",
            "Check ECC width",
            "Please check bach ECC",
            msg_type="question",
            repo="/Users/marinus/Dev/bach",
        )
        m_unrelated = self.store.send_message(
            "codex",
            "agy",
            "General sync",
            "Random question with no project",
            msg_type="question",
        )
        m_codex_only = self.store.send_message(
            "codex",
            "agy",
            "Bridge question",
            "Need info on Bridge",
            msg_type="question",
            repo="/Users/marinus/Lab/CodexProjects/Bridge",
        )

        created_calls = []
        sent_calls = []

        def fake_create(project_id, prompt, **kwargs):
            created_calls.append((project_id, prompt, kwargs))
            return {"ok": True, "returncode": 0, "conversation_id": "conv-de-new", "project_id": project_id}

        def fake_send(conv_id, prompt, **kwargs):
            sent_calls.append((conv_id, prompt))
            return {"ok": True, "returncode": 0}

        res = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_000.0,
            sender=fake_send,
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
            project_creator=fake_create,
            registry_path=self.reg_path,
            projects_dir=self.projects_dir,
        )

        self.assertEqual(res["action"], "dispatch")
        # DE-代码 mail created a new conversation directly in DE-代码 project
        self.assertEqual(len(created_calls), 1)
        self.assertEqual(created_calls[0][0], "e45a21a6-7766-4ea4-98da-716e8fcb98fe")
        self.assertIn(m_de["id"], created_calls[0][1])

        # Unrelated / codex-only fell back to router 8d7c3c4b (one delivered, second deferred busy)
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(sent_calls[0][0], "8d7c3c4b-4adb-4277-b66e-bb19030c2b96")
        self.assertTrue(
            any(
                d["msg_id"] == m_de["id"]
                and d.get("action_type") == "create_conversation"
                and d.get("project_id") == "e45a21a6-7766-4ea4-98da-716e8fcb98fe"
                for d in res["session_dispatches"]
            )
        )
        # Subsequent poll must not re-dispatch m_de (already marked handled in Desktop)
        created_calls.clear()
        res2 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_120.0,
            sender=fake_send,
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
            project_creator=fake_create,
            registry_path=self.reg_path,
            projects_dir=self.projects_dir,
        )
        self.assertEqual(created_calls, [])
        self.assertIn(m_codex_only["id"], [d["msg_id"] for d in res["session_dispatches"] + res2["session_dispatches"]])
        self.assertIn(m_unrelated["id"], [d["msg_id"] for d in res["session_dispatches"] + res2["session_dispatches"]])

    def test_desktop_mode_falls_back_to_router_when_create_fails(self) -> None:
        self._write_sessions()
        self.store.send_message(
            "codex",
            "agy",
            "Sync DTE MAS",
            "Check docs",
            msg_type="question",
            touched_files=["dte-doc-sync-1221/dte_mas.md"],
        )
        sent_calls = []

        def failing_create(project_id, prompt, **kwargs):
            return {"ok": False, "returncode": 1, "status": "error", "error": "LS down"}

        def fake_send(conv_id, prompt, **kwargs):
            sent_calls.append(conv_id)
            return {"ok": True, "returncode": 0}

        res = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_000.0,
            sender=fake_send,
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
            project_creator=failing_create,
            registry_path=self.reg_path,
            projects_dir=self.projects_dir,
        )
        self.assertEqual(res["action"], "dispatch")
        self.assertEqual(sent_calls, ["8d7c3c4b-4adb-4277-b66e-bb19030c2b96"])

    def test_legacy_spawn_mode_creates_in_target_project_and_falls_back_for_unmatched(self) -> None:
        m_pptb = self.store.send_message(
            "codex",
            "agy",
            "PPTB eval failure",
            "Check scorer",
            msg_type="question",
            repo="/Users/marinus/Dev/ppt_benchmark",
        )
        m_misc = self.store.send_message(
            "codex",
            "agy",
            "Random note",
            "No matching initiative",
            msg_type="question",
        )

        created = []
        launched = []

        def fake_create(project_id, prompt, **kwargs):
            created.append((project_id, kwargs.get("title", ""), prompt))
            return {"ok": True, "returncode": 0, "conversation_id": "conv-pptb-1", "project_id": project_id}

        def fake_launch(prompt, **kwargs):
            launched.append(prompt)
            return {"ok": True, "returncode": 0}

        res = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_000.0,
            launcher=fake_launch,
            project_creator=fake_create,
            registry_path=self.reg_path,
            projects_dir=self.projects_dir,
        )
        self.assertEqual(res["action"], "dispatch")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0], "9d69ae29-c162-40ca-9c6f-55b6ab511394")
        self.assertIn(m_pptb["id"], created[0][2])
        self.assertEqual(len(launched), 1)
        self.assertIn(m_misc["id"], launched[0])
        self.assertEqual(len(res["project_dispatches"]), 1)
        self.assertEqual(res["project_dispatches"][0]["project_id"], "9d69ae29-c162-40ca-9c6f-55b6ab511394")


class SessionSpawnTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "mail_home"
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.reg_path, self.projects_dir = _make_fixture_registry(self.root)
        self.router_cid = "8d7c3c4b-4adb-4277-b66e-bb19030c2b96"
        self.core = Desktop(self.store, "agy")
        self.core.register(self.router_cid, self.root, role="router")

    def _run_cli(self, *argv: str) -> tuple[int, dict]:
        from agent_mail import cli as amail_cli

        buf = io.StringIO()
        with (
            patch.object(pr, "DEFAULT_REGISTRY_PATH", self.reg_path),
            patch.object(pr, "DEFAULT_PROJECTS_DIR", self.projects_dir),
            patch("sys.stdout", buf),
        ):
            rc = amail_cli.main(["--home", str(self.home), *argv])
        raw = buf.getvalue().strip()
        return rc, (json.loads(raw) if raw else {})

    def test_list_available_projects_excludes_sidecar_and_codex_only(self) -> None:
        available = pr.list_available_projects(
            registry_path=self.reg_path, projects_dir=self.projects_dir
        )
        pids = {p["project_id"] for p in available}
        names = {p["project_name"] for p in available}
        self.assertIn("e45a21a6-7766-4ea4-98da-716e8fcb98fe", pids)
        self.assertIn("5b6dc52c-2f44-456d-a5f6-51c8fd7c00d7", pids)
        self.assertNotIn("ff3ba830-fdec-4157-abac-5a70de6f6fbc", pids)
        self.assertNotIn("agent-mail-agy-autopilot", names)
        self.assertNotIn("Bridge", names)
        self.assertNotIn("前沿探索-对外合作", names)

    def test_resolve_target_project_matches_id_name_initiative_and_rejects_forbidden(self) -> None:
        by_id = pr.resolve_target_project(
            "E45A21A6-7766-4EA4-98DA-716E8FCB98FE",
            registry_path=self.reg_path,
            projects_dir=self.projects_dir,
        )
        self.assertEqual(by_id["project_name"], "DE-代码")

        by_name = pr.resolve_target_project(
            "de-代码",
            registry_path=self.reg_path,
            projects_dir=self.projects_dir,
        )
        self.assertEqual(by_name["project_id"], "e45a21a6-7766-4ea4-98da-716e8fcb98fe")

        by_init = pr.resolve_target_project(
            "EXPLORE-PPTB",
            registry_path=self.reg_path,
            projects_dir=self.projects_dir,
        )
        self.assertEqual(by_init["project_id"], "9d69ae29-c162-40ca-9c6f-55b6ab511394")

        for forbidden in (
            "ff3ba830-fdec-4157-abac-5a70de6f6fbc",
            "agent-mail-agy-autopilot",
            "explore-external-coop",
            "Bridge",
            "前沿探索-对外合作",
            "does-not-exist",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {forbidden}"):
                pr.resolve_target_project(
                    forbidden,
                    registry_path=self.reg_path,
                    projects_dir=self.projects_dir,
                )

    def test_cli_session_spawn_registers_binds_and_updates_delivery(self) -> None:
        msg = self.store.send_message(
            "codex",
            "agy",
            "Need new session for DE work",
            "Please inspect RTL detail",
            msg_type="question",
        )
        # Simulate router having already triaged this message
        choice = self.core.route(msg)
        self.assertIsNotNone(choice)
        self.assertEqual(choice["session_id"], self.router_cid)
        self.assertTrue(self.core.reserve(msg, choice))
        self.assertTrue(self.core.finish(msg["id"], "delivered"))
        self.assertEqual(self.core.delivery(msg["id"])["state"], "triaged")

        captured = {}

        def fake_create(project_id, prompt, **kwargs):
            captured["project_id"] = project_id
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return {
                "ok": True,
                "returncode": 0,
                "status": "created",
                "conversation_id": "conv-spawned-de-001",
                "project_id": project_id,
                "error": "",
            }

        with patch.object(pr, "create_conversation_in_project", side_effect=fake_create):
            rc, out = self._run_cli(
                "session",
                "spawn",
                "--as",
                "agy",
                "--message",
                msg["id"],
                "--project",
                "de-code",
                "--model",
                "flash",
                "--json",
            )

        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["conversation_id"], "conv-spawned-de-001")
        self.assertEqual(out["project_id"], "e45a21a6-7766-4ea4-98da-716e8fcb98fe")
        self.assertEqual(out["project_name"], "DE-代码")
        self.assertEqual(out["thread_id"], msg["thread_id"])
        self.assertEqual(out["msg_id"], msg["id"])

        self.assertEqual(captured["project_id"], "e45a21a6-7766-4ea4-98da-716e8fcb98fe")
        self.assertEqual(captured["kwargs"].get("model"), "flash")
        self.assertIn(msg["id"], captured["prompt"])
        self.assertIn("DE-代码", captured["prompt"])

        # Worker is registered in Desktop
        sessions = self.core.sessions()
        self.assertIn("conv-spawned-de-001", sessions)
        self.assertEqual(sessions["conv-spawned-de-001"]["role"], "worker")
        self.assertEqual(sessions["conv-spawned-de-001"]["project"], "DE-代码")

        # Original delivery is marked handled and will not re-triage
        delivery = self.core.delivery(msg["id"])
        self.assertEqual(delivery["state"], "handled")
        self.assertEqual(delivery["sid"], "conv-spawned-de-001")
        self.assertEqual(delivery["role"], "worker")
        self.assertEqual(delivery["reason"], "router-spawn")
        self.assertIsNone(self.core.route(msg))

        # Thread is bound so subsequent follow-ups route directly to the spawned worker
        followup = self.store.send_message(
            "codex",
            "agy",
            "Re: Need new session for DE work",
            "Follow-up detail",
            msg_type="question",
            reply_to=msg["id"],
        )
        next_choice = self.core.route(followup)
        self.assertIsNotNone(next_choice)
        self.assertEqual(next_choice["session_id"], "conv-spawned-de-001")
        self.assertEqual(next_choice["role"], "worker")

    def test_cli_session_spawn_rejects_invalid_inputs_without_creating(self) -> None:
        msg = self.store.send_message(
            "codex",
            "agy",
            "Reject test",
            "Body",
            msg_type="question",
        )
        with patch.object(
            pr,
            "create_conversation_in_project",
            side_effect=AssertionError("must not call CreateConversation"),
        ):
            # Non-agy agent rejected
            rc, out = self._run_cli(
                "session",
                "spawn",
                "--as",
                "codex",
                "--message",
                msg["id"],
                "--project",
                "de-code",
                "--json",
            )
            self.assertEqual(rc, 1)
            self.assertFalse(out["ok"])

            # Sidecar project rejected
            rc, out = self._run_cli(
                "session",
                "spawn",
                "--as",
                "agy",
                "--message",
                msg["id"],
                "--project",
                "ff3ba830-fdec-4157-abac-5a70de6f6fbc",
                "--json",
            )
            self.assertEqual(rc, 1)
            self.assertFalse(out["ok"])

            # Codex-only initiative rejected
            rc, out = self._run_cli(
                "session",
                "spawn",
                "--as",
                "agy",
                "--message",
                msg["id"],
                "--project",
                "explore-external-coop",
                "--json",
            )
            self.assertEqual(rc, 1)
            self.assertFalse(out["ok"])

            # Unknown project rejected
            rc, out = self._run_cli(
                "session",
                "spawn",
                "--as",
                "agy",
                "--message",
                msg["id"],
                "--project",
                "unknown-project",
                "--json",
            )
            self.assertEqual(rc, 1)
            self.assertFalse(out["ok"])


if __name__ == "__main__":
    unittest.main()
