"""No mailbox, real account, or network model is used by these tests."""

import json
import os
import shlex
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from agent_mail import review_projects as jobs


class ProjectJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        cwd = str(root)
        self.row = dict(id="p", name="项目", roots=[dict(path=cwd)], metadata={})
        self.project = dict(id="p", label="项目", path=cwd)
        self.thread = dict(
            id="session", projectId="p", cwd=cwd, path=str(root / "new.jsonl"),
            environments=[dict(environmentId="local", cwd=cwd, runtimeWorkspaceRoots=[cwd])],
            status=dict(type="idle"), ephemeral=False, turns=[],
        )
        self.policy = dict(type="readOnly", networkAccess=False)
        self.response = dict(
            thread=self.thread, cwd=cwd, sandbox=self.policy, runtimeWorkspaceRoots=[cwd],
            approvalPolicy="never", approvalsReviewer="user",
        )
        self.user = dict(type="userMessage", content=[dict(type="text", text="要求")])
        self.answer = dict(type="agentMessage", text="结果", phase="final_answer")
        self.done = dict(id="turn", status="completed", completedAt=10)
        self.full = dict(self.done, items=[self.user, self.answer], itemsView="full")
        self.ready = Mock(return_value=True)
        self.created = Mock()
        self.sent = []
        self.server = Mock()
        self.server.rpc.side_effect = self.rpc
        self.server.last.side_effect = [self.done, self.full]
        private = patch.object(jobs.codex_transport, "private_server")
        private.start().return_value.__enter__.return_value = self.server
        self.addCleanup(private.stop)
        sleep = patch.object(jobs.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def rpc(self, method, **params):
        if method == "project/read":
            self.assertEqual(params, {"projectId": "p"})
            return {"project": self.row}
        if method == "config/read":
            return dict(config={"mcp_servers": {"extra": {}}, "plugins": {"plugin": {}}})
        if method == "thread/start":
            self.assertEqual(self.ready.call_count, 1)
            self.start = params
            return self.response
        if method == "thread/read":
            return {"thread": self.thread}
        if method == "thread/turns/list":
            return {"data": [self.full]}
        if method == "turn/start":
            self.created.assert_called_once_with("session")
            self.assertEqual(self.ready.call_count, 2)
            self.sent.append(params)
            self.user.setdefault("clientId", params["clientUserMessageId"])
            return dict(turn={"id": "turn"})
        self.fail(method)

    def submit(self, **kwargs):
        return jobs.run(self.project, "要求", self.ready, self.created, **kwargs)

    def test_only_existing_local_single_roots_paginated(self):
        path = self.project["path"]
        self.server.rpc.side_effect = [
            dict(data=[
                dict(self.row, roots=[]), dict(self.row, roots=self.row["roots"] * 2),
                dict(self.row, roots=[dict(path=path, host="ssh")]),
                dict(self.row, roots=[dict(path=str(Path(path) / "missing"))]),
                dict(self.row, roots=[dict(path=".")]), dict(self.row, archived=True),
                dict(self.row, metadata={"hostId": "ssh"}), dict(self.row, name="\n"),
                dict(self.row, roots=[dict(path="//server/share")]),
            ], nextCursor="more"), dict(data=[self.row]),
        ]
        self.assertEqual(jobs.projects(), [self.project])
        self.assertEqual(self.server.rpc.call_args.kwargs["cursor"], "more")

    def test_lookup_confined_to_one_local_account_and_project(self):
        row = dict(self.thread, source="vscode", projectId=None, name="Older conversation")
        def rpc(method, **args):
            if method == "thread/list":
                self.assertEqual(args["cwd"], self.project["path"])
                self.assertTrue(args["currentAccountOnly"])
                self.assertFalse(args["archived"])
                return dict(data=[row, dict(row, projectId="foreign"), dict(row, cwd="/"),
                                  dict(row, archived=True), dict(row, parentThreadId="parent")])
            return self.rpc(method, **args)
        self.server.rpc.side_effect = rpc
        self.server.check.return_value = "prev"
        with patch.object(jobs, "projects", return_value=[self.project]):
            target, = jobs.sessions(self.project)
            self.assertEqual(target["title"], "Older conversation")
            self.assertEqual(target["last"], "prev")
        with patch.object(jobs, "projects", return_value=[self.project, dict(self.project, id="other")]):
            self.assertFalse(list(jobs.sessions(self.project)))

    def test_duplicate_project_or_repeated_page_fails(self):
        for rows in ([self.row, self.row], []):
            self.server.rpc.side_effect = None
            self.server.rpc.return_value = dict(data=rows, nextCursor="loop")
            with self.assertRaises((ValueError, RuntimeError)):
                jobs.projects()

    def test_read_only_receipt_retries_only_initial_read(self):
        self.server.last.side_effect = [
            RuntimeError("thread/turns/list"), {}, dict(id="turn", status="inProgress"),
            self.done, self.full,
        ]
        self.assertEqual(self.submit(), dict(session="session", turn_id="turn", summary="结果"))
        self.assertEqual(self.start["projectId"], "p")
        self.assertEqual(self.start["sandbox"], "read-only")
        self.assertFalse(self.start["allowProviderModelFallback"])
        self.assertFalse(self.start["config"]["mcp_servers"]["extra"]["enabled"])
        self.assertFalse(self.start["config"]["plugins"]["plugin"]["enabled"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["sandboxPolicy"], self.policy)
        self.assertEqual(self.sent[0]["approvalPolicy"], "never")
        self.assertEqual(self.sent[0]["input"], self.user["content"])

    def test_explicit_work_permission_is_confined(self):
        self.response["approvalPolicy"] = "on-request"
        self.policy.update(type="workspaceWrite", writableRoots=[],
                           excludeSlashTmp=True, excludeTmpdirEnvVar=True)
        self.submit(work=True)
        self.assertEqual(self.start["sandbox"], "workspace-write")
        self.assertEqual(self.sent[0]["approvalPolicy"], "on-request")
        self.assertEqual(self.sent[0]["approvalsReviewer"], "user")
        self.assertEqual(self.sent[0]["runtimeWorkspaceRoots"], [self.project["path"]])
        self.assertEqual(self.sent[0]["sandboxPolicy"], self.policy)

    def test_scope_drift_and_implicit_write_refused(self):
        for bad in ("yes", 1, None, True):
            self.ready.reset_mock()
            with self.assertRaises((ValueError, RuntimeError)):
                self.submit(work=bad)
        for target, changes in [
            (self.thread, dict(projectId="other", canAcceptDirectInput=False, cwd="/", ephemeral=True,
                               environments=[], path=str(Path("archived_sessions") / "old.jsonl"))),
            (self.response, dict(approvalsReviewer="auto_review", approvalPolicy="on-request",
                                 activePermissionProfile="other", runtimeWorkspaceRoots=["/"])),
            (self.policy, dict(networkAccess=True, type="dangerFullAccess")),
            (self.row, dict(roots=[], metadata={"archived": "true"})),
        ]:
            for key, value in changes.items():
                self.ready.reset_mock()
                with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaises(
                        (ValueError, RuntimeError)):
                    self.submit()
        self.created.assert_not_called()
        self.assertFalse(self.sent)

    def test_revocation_prevents_creation_or_submission(self):
        self.ready.return_value = False
        with self.assertRaises(ValueError):
            self.submit()
        self.assertFalse(hasattr(self, "start"))
        self.ready.reset_mock()
        self.ready.side_effect = [True, False]
        with self.assertRaises(ValueError):
            self.submit()
        self.created.assert_called_once_with("session")
        self.assertFalse(self.sent)

    def test_project_moved_after_creation(self):
        self.created.side_effect = lambda sid: self.row.update(roots=[])
        with self.assertRaises(ValueError):
            self.submit()
        self.assertFalse(self.sent)

    def test_mismatched_or_hidden_result_is_never_forwarded(self):
        for target, changes in [
            (self.done, dict(status="failed", id="other")),
            (self.full, dict(status="interrupted", id="other", completedAt=None, error={"x": 1},
                             itemsView="summary", items=[self.user, self.user, self.answer])),
            (self.answer, dict(phase="commentary", moderation={"moderated": True}, text=" ")),
            (self.user, dict(clientId="foreign", content=[dict(type="text", text="other")])),
        ]:
            for key, value in changes.items():
                self.ready.reset_mock()
                self.created.reset_mock()
                self.user.pop("clientId", None)
                self.server.last.side_effect = [self.done, self.full]
                with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaises(RuntimeError):
                    self.submit()

    def test_only_persisted_receipt_is_recovered_after_incomplete_read(self):
        self.server.last.side_effect = [self.done, dict(self.full, items=[self.user, {"type": "reasoning"}])]
        result = self.submit()
        self.assertEqual(result["summary"], "结果")
        self.assertEqual(len(self.sent), 1)
        self.created.assert_called_once()
        self.assertEqual(self.ready.call_count, 3)

    def test_unloaded_readback_checks_cwd_turn_client_and_single_turn(self):
        self.thread.update(status={"type": "notLoaded"}, environments=None)
        self.user["clientId"] = "client"
        params = (self.project, "session", "turn", "client", "要求", self.thread["path"],
                  Path(self.project["path"]).stat())
        self.assertEqual(jobs.read_result(*params)["summary"], "结果")
        for target, changes in ((self.thread, {"projectId": "other", "cwd": "/", "status": {"type": "active"}}),
                                (self.user, {"clientId": "wrong"}), (self.full, {"id": "other"})):
            for key, value in changes.items():
                with patch.dict(target, {key: value}), self.assertRaises((RuntimeError, ValueError)):
                    jobs.read_result(*params)
        self.server.rpc.side_effect = [dict(project=self.row), dict(thread=self.thread),
                                       dict(data=[self.full, self.full])]
        with self.assertRaises(RuntimeError):
            jobs.read_result(*params)
        self.assertFalse(self.sent)

    def test_timeout_does_not_resend(self):
        self.full["status"] = "interrupted"
        with patch.object(jobs.time, "monotonic", side_effect=[0, 901]), self.assertRaises(RuntimeError):
            self.submit()
        self.assertEqual(len(self.sent), 1)


@unittest.skipUnless(os.getenv("AMAIL_TEST_CODEX_BIN"), "optional isolated Codex Project smoke")
class ProjectSmoke(unittest.TestCase):
    def test_local_cli_project_and_turn_receipts(self):
        from tests.test_windows_transport import _CodexHome, _Model

        class Probe(_Model):
            """Request a write on each side of the temporary workspace boundary."""

            def do_POST(self):
                if os.name != "posix" or self.server.probes > self.server.calls:
                    return super().do_POST()
                self.server.probes += 1
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                call = dict(type="function_call", name="exec_command", call_id="probe", id="probe",
                            arguments=json.dumps(dict(cmd=self.server.command, login=False)))
                for event in [
                    dict(type="response.created", response={"id": "probe"}),
                    dict(type="response.output_item.done", item=call),
                    dict(type="response.completed", response={"id": "probe", "usage": {
                        "input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                    }}),
                ]:
                    self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())

        binary = Path(os.environ["AMAIL_TEST_CODEX_BIN"])
        self.assertTrue(binary.is_absolute() and binary.is_file())
        model = ThreadingHTTPServer(("127.0.0.1", 0), Probe)
        model.calls = model.probes = 0
        self.addCleanup(model.server_close)
        threading.Thread(target=model.serve_forever, daemon=True).start()
        self.addCleanup(model.shutdown)
        with _CodexHome() as directory:
            root = Path(directory).resolve()
            (root / "config.toml").write_text(
                'model_provider = "fixture"\nmodel = "test-only"\ncheck_for_update_on_startup = false\n'
                'approvals_reviewer = "auto_review"\n[sandbox_workspace_write]\nnetwork_access = true\n'
                f'writable_roots = [{json.dumps(str(root))}]\n'
                '[model_providers.fixture]\nname = "test-only"\n'
                f'base_url = "http://127.0.0.1:{model.server_port}/v1"\nwire_api = "responses"\n'
                'request_max_retries = 0\nstream_max_retries = 0\n[analytics]\nenabled = false\n',
                encoding="utf-8",
            )
            cwd = root / "work"
            cwd.mkdir()
            inside, outside = cwd / "inside", root / "outside"
            model.command = "; ".join(f"printf probe > {shlex.quote(str(p))}" for p in (inside, outside))
            env = {k: os.environ[k] for k in (
                "PATH", "PATHEXT", "LANG", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC",
                "PROGRAMFILES", "PROGRAMDATA", "USERNAME", "COMPUTERNAME",
            ) if k in os.environ}
            env.update(HOME=directory, CODEX_HOME=directory, AMAIL_CODEX_BIN=str(binary),
                       USERPROFILE=directory, APPDATA=directory, LOCALAPPDATA=directory,
                       TEMP=directory, TMP=directory, TMPDIR=directory)
            with patch.dict(os.environ, env, clear=True):
                with jobs._server() as seed:
                    self.assertEqual(seed.rpc("project/list")["data"], [])
                    project = seed.rpc("project/create", name="Smoke", roots=[dict(path=str(cwd))],
                                       idempotencyKey=str(uuid.uuid4()))["project"]
                choices = jobs.projects()
                self.assertEqual(choices, [dict(id=project["id"], label="Smoke", path=str(cwd))])
                sessions = []
                for work in (False, True):
                    result = jobs.run(choices[0], "fixture 中文", lambda: True, sessions.append, work=work)
                    self.assertEqual(result["summary"], "ok")
                    self.assertEqual(result["session"], sessions[-1])
                    self.assertTrue(result["turn_id"])
                    if os.name == "posix":
                        self.assertEqual(inside.exists(), work)
                        self.assertFalse(outside.exists())
                self.assertEqual(len(set(sessions)), 2)
                self.assertEqual(model.calls, 2)
                target, = jobs.sessions(choices[0], sid=sessions[1])
                inside.unlink(missing_ok=True)
                resumed = jobs.run(choices[0], "follow up", lambda: True, sessions.append, target=target)
                self.assertEqual(resumed["session"], result["session"])
                self.assertNotEqual(resumed["turn_id"], result["turn_id"])
                self.assertEqual(resumed["summary"], "ok")
                self.assertFalse(inside.exists())
                self.assertFalse(outside.exists())
                with self.assertRaises(jobs.codex_transport.Busy):
                    jobs.run(choices[0], "stale", lambda: True, sessions.append, target=target)
                self.assertEqual(model.calls, 3)
