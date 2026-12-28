import ast
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail import team_live
from agent_mail.mailbox_api import request
from agent_mail.store import MailStore


@contextlib.contextmanager
def _ensure_fcntl_for_import():
    try:
        import fcntl  # noqa: F401
    except ImportError:
        fake = SimpleNamespace(LOCK_EX=2, LOCK_UN=8, flock=lambda *a, **k: None)
        with patch.dict(sys.modules, {"fcntl": fake}):
            yield
        return
    yield


def _has_kw(call: ast.Call, name: str) -> bool:
    return any(k.arg == name for k in call.keywords)


def _get_kw(call: ast.Call, name: str):
    for k in call.keywords:
        if k.arg == name:
            return k.value
    return None


def _is_binary_mode(node) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and "b" in node.value


class Utf8EncodingTests(unittest.TestCase):
    def test_external_thread_reads_utf8_draft_suggestion(self):
        suggestion = "两封回信都收到了，谢谢！这封是静默对照——包含“引号”、句号。和省略号…"
        with self.assertRaises(UnicodeDecodeError):
            suggestion.encode("utf-8").decode("gbk")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = str(root / "home")
            env_patch = {
                "HOME": fake_home,
                "USERPROFILE": fake_home,
                "AGENT_MAIL_HOME": "",
            }
            with patch.dict(os.environ, env_patch), _ensure_fcntl_for_import():
                internal = MailStore()
                internal.init()
                box = mb.bind("ext", "owner/box", 42, "human", ["chelsea"])
                store = mb.open_box(box)
                sent = MailStore.send_message(
                    store, "human", ["chelsea"], "联测主题", "正文内容", repo="demo"
                )
                store._atomic_write_json(
                    store.tmp_dir / ("draft-" + sent["id"] + ".json"),
                    {"body": suggestion},
                )

                server = SimpleNamespace(store=internal)
                thread = request(
                    server,
                    {
                        "action": "thread",
                        "store_id": box["store_id"],
                        "thread_id": sent["id"],
                        "identity": "human",
                    },
                    "POST",
                )
                self.assertEqual(thread["messages"][0]["suggestion"], suggestion)

    def test_afk_switch_writes_utf8_cleanly(self):
        try:
            from agent_mail import afk
        except ImportError:
            self.skipTest("afk locking requires fcntl on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            res = afk.switch(home, "/afk:on")
            self.assertTrue(res["enabled"])
            self.assertTrue(afk.status(home)["enabled"])

    def test_team_live_subprocess_uses_utf8_encoding(self):
        answer_text = "收到，中文标点测试——“引号”、句号。省略号…"
        with self.assertRaises(UnicodeDecodeError):
            answer_text.encode("utf-8").decode("gbk")

        codex_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": json.dumps({"answer": answer_text}, ensure_ascii=False),
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        agy_stdout = "\n".join(
            [
                json.dumps({"event": "init"}),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "structured_output": {"answer": answer_text},
                            "usage": {},
                        },
                    },
                    ensure_ascii=False,
                ),
            ]
        )

        captured = []

        def fake_run(cmd, **kwargs):
            captured.append(kwargs)
            stdout = codex_stdout if "exec" in cmd else agy_stdout
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        rows = [{"speaker": "peer", "subject": "测试", "body": answer_text}]
        with (
            patch("agent_mail.team_live.shutil.which", return_value="fake-cli"),
            patch("agent_mail.team_live.subprocess.run", side_effect=fake_run),
        ):
            self.assertEqual(str(team_live._model("gpt-5", rows)), answer_text)
            self.assertEqual(str(team_live._model_agy("gemini-2.5-pro", rows)), answer_text)

        self.assertEqual(len(captured), 2)
        for kwargs in captured:
            self.assertEqual(kwargs.get("encoding"), "utf-8")

    def test_all_agent_mail_text_io_and_subprocess_specify_encoding(self):
        pkg_root = Path(__file__).resolve().parent.parent / "agent_mail"
        violations = []

        for path in sorted(pkg_root.rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if isinstance(fn, ast.Attribute):
                    name = fn.attr
                elif isinstance(fn, ast.Name):
                    name = fn.id
                else:
                    continue

                if name in ("read_text", "write_text"):
                    if not _has_kw(node, "encoding"):
                        violations.append(f"{path.name}:{node.lineno} {name}() missing encoding")
                elif name in ("open", "fdopen"):
                    if (
                        isinstance(fn, ast.Attribute)
                        and isinstance(fn.value, ast.Name)
                        and fn.value.id in ("os", "opener", "urllib")
                        and name == "open"
                    ):
                        continue
                    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Call):
                        continue
                    mode = _get_kw(node, "mode")
                    if mode is None:
                        if name == "open" and isinstance(fn, ast.Name) and len(node.args) >= 2:
                            mode = node.args[1]
                        elif name == "open" and isinstance(fn, ast.Attribute) and len(node.args) >= 1:
                            mode = node.args[0]
                        elif name == "fdopen" and len(node.args) >= 2:
                            mode = node.args[1]
                    if not _is_binary_mode(mode) and not _has_kw(node, "encoding"):
                        violations.append(f"{path.name}:{node.lineno} {name}() missing encoding")
                elif name in ("NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile"):
                    mode = _get_kw(node, "mode")
                    if mode is None and len(node.args) >= 1:
                        mode = node.args[0]
                    if mode is not None and not _is_binary_mode(mode) and not _has_kw(node, "encoding"):
                        violations.append(f"{path.name}:{node.lineno} {name}() missing encoding")
                elif name in ("run", "Popen", "check_output", "check_call"):
                    if (
                        isinstance(fn, ast.Attribute)
                        and isinstance(fn.value, ast.Name)
                        and fn.value.id == "subprocess"
                    ):
                        has_text = _has_kw(node, "text") or _has_kw(node, "universal_newlines")
                        if has_text and not _has_kw(node, "encoding"):
                            violations.append(
                                f"{path.name}:{node.lineno} subprocess.{name}() with text mode missing encoding"
                            )
                elif name == "TextIOWrapper":
                    if not _has_kw(node, "encoding"):
                        violations.append(f"{path.name}:{node.lineno} TextIOWrapper() missing encoding")

        self.assertEqual(violations, [], "Missing explicit encoding:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
