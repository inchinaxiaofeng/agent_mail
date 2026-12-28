import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_mail import team_delivery as td
from agent_mail import team_live as live
from agent_mail.store import ValidationError


class LiveModelAndEffortTests(unittest.TestCase):
    def test_available_live_models_reads_codex_cache_and_keeps_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            codex_dir = fake_home / ".codex"
            codex_dir.mkdir(parents=True)
            (codex_dir / "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-6.3-astra",
                                "supported_reasoning_levels": [
                                    {"effort": "low"},
                                    {"effort": "medium"},
                                    {"effort": "high"},
                                    {"effort": "xhigh"},
                                ],
                            },
                            {
                                "slug": "codex-auto-review",
                                "supported_reasoning_levels": [{"effort": "medium"}],
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(Path, "home", return_value=fake_home):
                models = td._available_live_models("codex-live", "gpt-6.1-terra")

        ids = [m["id"] for m in models]
        self.assertIn("gpt-6.3-astra", ids)
        self.assertIn("gpt-6.1-terra", ids)
        self.assertNotIn("codex-auto-review", ids)
        astra = next(m for m in models if m["id"] == "gpt-6.3-astra")
        self.assertEqual(astra["efforts"], ["low", "medium", "high", "xhigh"])

    def test_codex_model_passes_reasoning_effort_and_ignores_metadata_warning(self):
        captured = {}
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_0",
                            "type": "error",
                            "message": "Model metadata for `gpt-6.3-astra` not found. Defaulting to fallback metadata.",
                        },
                    }
                ),
                json.dumps({"type": "turn.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_1",
                            "type": "agent_message",
                            "text": json.dumps({"answer": "收到"}),
                        },
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}),
            ]
        )

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        rows = [{"speaker": "peer", "subject": "测试", "body": "你好"}]
        with (
            patch("agent_mail.team_live.shutil.which", return_value="fake-codex"),
            patch("agent_mail.team_live.subprocess.run", side_effect=fake_run),
        ):
            ans = live._model("gpt-6.3-astra", rows, effort="high")

        self.assertEqual(str(ans), "收到")
        self.assertIn("model_reasoning_effort=high", captured["cmd"])
        self.assertEqual(captured["timeout"], 240)

    def test_codex_model_still_rejects_non_metadata_error_or_tool_activity(self):
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_0", "type": "command_execution", "command": "ls"},
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        rows = [{"speaker": "peer", "subject": "测试", "body": "你好"}]
        with (
            patch("agent_mail.team_live.shutil.which", return_value="fake-codex"),
            patch(
                "agent_mail.team_live.subprocess.run",
                return_value=subprocess.CompletedProcess(["fake-codex"], 0, stdout, ""),
            ),
        ):
            with self.assertRaises(ValidationError):
                live._model("gpt-6.3-astra", rows, effort="medium")

    def test_agy_model_passes_configured_effort(self):
        captured = {}
        stdout = "\n".join(
            [
                json.dumps({"event": "init"}),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "num_turns": 1,
                            "response": json.dumps({"answer": "ok"}),
                            "usage": {},
                        },
                    }
                ),
            ]
        )

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        rows = [{"speaker": "peer", "subject": "测试", "body": "你好"}]
        with (
            patch("agent_mail.team_live.shutil.which", return_value="/usr/local/bin/agy"),
            patch("agent_mail.team_live._agy_live_command", return_value=["/usr/local/bin/agy"]),
            patch("agent_mail.team_live.subprocess.run", side_effect=fake_run),
        ):
            ans = live._model_agy("gemini-2.5-pro", rows, effort="high")

        self.assertEqual(str(ans), "ok")
        idx = captured["cmd"].index("--effort")
        self.assertEqual(captured["cmd"][idx + 1], "high")
        self.assertEqual(captured["timeout"], 240)

    def test_update_live_receiver_updates_model_and_effort_and_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = str(root / "home")
            env_patch = {"HOME": fake_home, "USERPROFILE": fake_home, "AGENT_MAIL_HOME": ""}
            with (
                patch.dict(os.environ, env_patch),
                patch("agent_mail.live_platform._windows_private", return_value=True),
                patch("agent_mail.live_platform.private_directory", side_effect=lambda p: p.mkdir(parents=True, exist_ok=True)),
            ):
                from agent_mail import mailboxes as mb
                from agent_mail import team
                from agent_mail.frontmatter import dump_frontmatter
                from agent_mail.ids import generate_id
                from agent_mail.models import Message

                box = mb.bind(
                    "ppt",
                    "owner/ppt",
                    99,
                    "human@alice",
                    ["codex@alice", "human@bob"],
                    local_agents=["codex@alice"],
                )
                store = mb.open_box(box)
                for author, body in [
                    (
                        "human@alice",
                        json.dumps(
                            {
                                "kind": "profile",
                                "username": "alice",
                                "agents": [
                                    {"name": "human", "type": "human", "enabled": True},
                                    {"name": "codex", "type": "codex-desktop", "enabled": True},
                                ],
                            }
                        ),
                    ),
                    (
                        "human@bob",
                        json.dumps(
                            {
                                "kind": "profile",
                                "username": "bob",
                                "agents": [{"name": "human", "type": "human", "enabled": True}],
                            }
                        ),
                    ),
                ]:
                    mid = generate_id()
                    msg = Message(
                        id=mid,
                        type="note",
                        from_agent=author,
                        to=["all@all"],
                        subject="dir",
                        created_at="2026-12-28T00:00:00.000Z",
                        node="local",
                        thread_id=mid,
                        refs=[team.DIRECTORY, "amail:key:test", "amail:sig:test"],
                        body=body,
                    )
                    rendered = dump_frontmatter(msg.to_frontmatter(), msg.body)
                    store._atomic_write_text(store.messages_dir / f"{mid}_{author.replace('@', '-')}_note.md", rendered)
                files = {}
                for path in store.messages_dir.glob("*.md"):
                    raw = path.read_bytes()
                    import hashlib
                    sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                    files["messages/" + path.name] = sha
                store._atomic_write_json(
                    store.tmp_dir / "verified.json",
                    {
                        "head": "0" * 40,
                        "files": files,
                        "keys": {"alice": "test", "bob": "test"},
                        "verified_store": box["store_id"],
                        "unsigned": {},
                    },
                )
                td.register(
                    box,
                    "codex@alice",
                    "team-live",
                    "codex-live",
                    default=True,
                    client="cli",
                    live_peer=["*"],
                    live_model="gpt-6.1-terra",
                )
                snap = td.VerifiedInbox(store)
                before = td.live_receivers(snap)[0]
                self.assertEqual(before["model"], "gpt-6.1-terra")
                self.assertEqual(before["reasoning_effort"], "low")

                with self.assertRaises(ValidationError):
                    td.update_live_receiver(
                        store,
                        {
                            "client": "cli",
                            "receiver": "codex@alice",
                            "session": "team-live",
                            "version": before["version"],
                            "enabled": True,
                            "peers": ["*"],
                            "model": "gpt-6.3-astra",
                            "reasoning_effort": "invalid-level",
                        },
                    )

                with self.assertRaises(ValidationError):
                    td.update_live_receiver(
                        store,
                        {
                            "client": "cli",
                            "receiver": "codex@alice",
                            "session": "team-live",
                            "version": before["version"],
                            "enabled": True,
                            "peers": ["*"],
                            "model": "bad model with spaces",
                            "reasoning_effort": "high",
                        },
                    )

                updated = td.update_live_receiver(
                    store,
                    {
                        "client": "cli",
                        "receiver": "codex@alice",
                        "session": "team-live",
                        "version": before["version"],
                        "enabled": True,
                        "peers": ["*"],
                        "model": "gpt-6.3-astra",
                        "reasoning_effort": "high",
                    },
                )
                self.assertEqual(updated["model"], "gpt-6.3-astra")
                self.assertEqual(updated["reasoning_effort"], "high")
                self.assertNotEqual(updated["version"], before["version"])

                # Omitting model/reasoning_effort when toggling enabled preserves them
                toggled = td.update_live_receiver(
                    store,
                    {
                        "client": "cli",
                        "receiver": "codex@alice",
                        "session": "team-live",
                        "version": updated["version"],
                        "enabled": False,
                        "peers": ["*"],
                    },
                )
                self.assertFalse(toggled["enabled"])
                self.assertEqual(toggled["model"], "gpt-6.3-astra")
                self.assertEqual(toggled["reasoning_effort"], "high")


if __name__ == "__main__":
    unittest.main()
