"""Codex stdio transport tests. All threads, prompts and model responses are local."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agent_mail import codex_transport as transport, desktop


# Run the other side of both OS pipes in a child. No console encoding or
# shell interpolation should ever affect the actual queue payload.
_PEER = r"""
import json, os, sys, time
scenario = sys.argv[1]
assert sys.argv[2:] == ["app-server", "--listen", "stdio://"]
queued = None
resumed = False

def send(obj):
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode() + b"\n")
    sys.stdout.buffer.flush()

for line in sys.stdin.buffer:
    req = json.loads(line)
    method, params = req["method"], req.get("params", {})
    if method == "initialized":
        continue
    if method == "initialize":
        assert params["capabilities"]["experimentalApi"]
        send({"id": "ask", "method": "item/commandExecution/requestApproval"})
        reply = json.loads(sys.stdin.buffer.readline())
        assert reply["id"] == "ask" and reply["error"]["code"] == -32601
        result = {}
    elif method == "stall":
        time.sleep(0.4)
        break
    elif method == "thread/read":
        result = {"thread": {"id": params["threadId"], "cwd": os.getcwd(),
                             "status": {"type": "active" if scenario == "busy" else "idle"}}}
    elif method == "thread/queue/list":
        result = {"data": ["other"] if scenario == "pending" else []}
    elif method == "thread/queue/add":
        assert queued is None and params["threadId"] == "sid"
        queued = params
        if scenario == "disconnect":
            break
        result = {"queuedSubmission": {"id": "q", "clientUserMessageId": queued["clientUserMessageId"]}}
    elif method == "thread/resume":
        assert queued and params["threadId"] == "sid"
        resumed = True
        result = {"thread": {"id": "sid"}}
    elif method == "thread/turns/list":
        turn = {"id": "after" if resumed else "before", "status": "completed", "completedAt": 1}
        if resumed and params["itemsView"] == "full":
            cid = "other" if scenario == "other" else queued["clientUserMessageId"]
            turn["items"] = [{"type": "userMessage", "clientId": cid, "content": queued["input"]}]
        result = {"data": [turn]}
    else:
        raise AssertionError(method)
    send({"id": req["id"], "result": result})
"""


@contextmanager
def _peer(scenario):
    popen = subprocess.Popen

    def launch(args, **kw):
        return popen([sys.executable, "-u", "-c", _PEER, scenario, *args[1:]], **kw)

    with patch.object(transport.subprocess, "Popen", launch), patch.object(
        transport.subprocess, "run", side_effect=AssertionError("No CLI fallback")
    ):
        connect = transport.private_server if os.name == "nt" else transport.stdio_server
        with connect(sys.executable) as server:
            yield server


class StdioTests(unittest.TestCase):
    def test_private_queue_exact_turn_and_denied_approval(self):
        with _peer("ok") as server:
            before = server.check("sid", str(Path.cwd()))
            text = '问题 "a&b" %VAR% | <file> \n' + "封" * 30000
            self.assertEqual(server.send("sid", before, text), "after")

    def test_wait_for_busy_or_queued(self):
        for state in ("busy", "pending"):
            with self.subTest(state=state), _peer(state) as server:
                with self.assertRaises(transport.Busy):
                    server.check("sid", str(Path.cwd()))

    def test_wrong_workspace(self):
        with _peer("ok") as server, self.assertRaises(ValueError):
            server.check("sid", str(Path.cwd().parent))

    def test_wrong_receipt_or_pipe_loss_does_not_resend(self):
        for state in ("other", "disconnect"):
            with self.subTest(state=state), _peer(state) as server:
                with self.assertRaises(RuntimeError):
                    server.send("sid", "before", "text")

    def test_silent_pipe_has_a_deadline(self):
        with _peer("ok") as server, patch.object(transport, "_RPC_TIMEOUT", 0.1):
            with self.assertRaises(TimeoutError):
                server.rpc("stall")

    def test_unsupported_rpc_does_not_retry(self):
        with _peer("ok") as server, self.assertRaises(RuntimeError):
            server.rpc("unsupported")


class _CodexHome(tempfile.TemporaryDirectory):
    """Allow Windows to release CLI file handles after app-server exits."""

    def cleanup(self):
        deadline = time.monotonic() + 12
        while True:
            try:
                return super().cleanup()
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33, 145) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)


class _Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.calls += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in [
            {"type": "response.created", "response": {"id": "resp-a"}},
            {"type": "response.output_item.done", "item": {
                "type": "message", "role": "assistant", "id": "msg-a",
                "content": [{"type": "output_text", "text": "ok"}],
            }},
            {"type": "response.completed", "response": {"id": "resp-a", "usage": {
                "input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
            }}},
        ]:
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())


@unittest.skipUnless(os.getenv("AMAIL_TEST_CODEX_BIN"), "optional isolated Codex CLI smoke")
class CodexSmoke(unittest.TestCase):
    def test_real_codex_across_processes(self):
        binary = Path(os.environ["AMAIL_TEST_CODEX_BIN"])
        self.assertTrue(binary.is_absolute() and binary.is_file())
        model = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
        model.calls = 0
        self.addCleanup(model.server_close)
        threading.Thread(target=model.serve_forever, daemon=True).start()
        self.addCleanup(model.shutdown)
        with _CodexHome() as home:
            root = Path(home).resolve()
            (root / "config.toml").write_text(
                'model_provider = "fixture"\nmodel = "test-only"\n'
                'check_for_update_on_startup = false\n[model_providers.fixture]\n'
                f'name = "test-only"\nbase_url = "http://127.0.0.1:{model.server_port}/v1"\n'
                'wire_api = "responses"\nrequest_max_retries = 0\nstream_max_retries = 0\n'
                '[analytics]\nenabled = false\n', encoding="utf-8",
            )
            env = {k: os.environ[k] for k in (
                "PATH", "PATHEXT", "LANG", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC",
                "PROGRAMFILES", "PROGRAMDATA", "USERNAME", "COMPUTERNAME",
            ) if k in os.environ}
            env.update(HOME=home, USERPROFILE=home, CODEX_HOME=home, AMAIL_CODEX_BIN=str(binary),
                       APPDATA=home, LOCALAPPDATA=home, TEMP=home, TMP=home, TMPDIR=home)
            with patch.dict(os.environ, env, clear=True):
                # The isolated profile is disposable. A transient helper on
                # Windows can outlive the CLI and hold the thread cwd open.
                workspace = Path(__file__).resolve().parent
                with transport.stdio_server(binary) as seed:
                    sid = seed.rpc(
                        "thread/start", cwd=str(workspace), approvalPolicy="never", sandbox="read-only",
                    )["thread"]["id"]
                    seed.rpc("turn/start", threadId=sid, input=[dict(type="text", text="first")])
                    for _ in range(100):
                        time.sleep(0.2)
                        try:
                            turn = seed.last(sid)
                        except RuntimeError:
                            continue  # Initial turn has not been persisted yet.
                        if turn.get("completedAt"):
                            self.assertEqual(turn["status"], "completed")
                            break
                    else:
                        self.fail("Seed turn did not finish")
                self.assertEqual(model.calls, 1)
                self.assertTrue(desktop.verify_codex(sid, workspace))
                connect = transport.private_server if os.name == "nt" else transport.stdio_server
                with connect(binary) as server:
                    before = server.check(sid, str(workspace))
                    self.assertEqual(model.calls, 1)
                    receipt = server.send(sid, before, '新邮件 & "first" %LOCAL%')
                    self.assertNotEqual(before, receipt)
                    self.assertEqual(server.last(sid)["id"], receipt)
                    self.assertEqual(server.rpc("thread/queue/list", threadId=sid)["data"], [])
                self.assertEqual(model.calls, 2)
