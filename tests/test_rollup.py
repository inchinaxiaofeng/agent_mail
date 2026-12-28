"""Exercise the actual CLI, lock and receipt with a simulated GitHub endpoint."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_mail import cli, github_auth, hub, mailboxes, rollup
from agent_mail.store import ValidationError

REPO = "example/team"
ROOT = "https://github.com/" + REPO
PROOF = "https://github.com/example/code/commit/"


def comment(num, parent, kind="issues", text="checked", key="sync"):
    return {
        "id": f"C{num}",
        "author": {"id": "U1", "login": "bob"},
        "lastEditedAt": None,
        "isMinimized": False,
        "body": f"[amail-board:v1 {key} put {parent}]\n{text}",
        "url": f"{ROOT}/{kind}/5#{kind[:-1]}comment-{num}",
    }


class Rollup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = os.environ.copy()
        self.config = Path(tmp.name) / "mailboxes.json"
        self.box = {
            "alias": "work",
            "me": "human@bob",
            "repository": REPO,
            "repository_id": "51",
            "enabled": True,
            "peers": ["codex@bob"],
            "store_id": "B" * 26,
            "github_auth": "keychain",
        }
        self.mount()
        self.real_request = hub.request
        for ctx in (
            patch.dict(os.environ, {}, clear=True),
            patch.object(mailboxes, "config", return_value=self.config),
            patch.object(github_auth, "token", return_value="test_only"),
            patch.object(hub, "request", side_effect=self.github),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.rows = [comment(101, 0)]
        self.target = []
        self.calls = []
        self.writer = "bob"
        self.lose = self.before = self.stale = False
        self.kind = "issues"

    def mount(self, **opts):
        self.config.write_text(json.dumps({"work": dict(self.box, **opts)}))

    def github(self, path, token, data=None, *, writing=False):
        self.assertEqual(token, "test_only")
        if path == "user":
            return {"login": "bob", "node_id": "U1"}
        if path == "repos/" + REPO:
            return {
                "full_name": REPO,
                "id": 51,
                "archived": False,
                "visibility": "private",
                "has_issues": True,
                "has_discussions": True,
                "default_branch": "main",
            }
        self.assertEqual(path, "graphql")
        query, v = data["query"], data["variables"]
        if writing:
            self.calls.append(v["i"])
            if v["i"].get("discussionId") == "D5":
                item = comment(102, 101, "discussions")
                item["body"] = v["i"]["body"]
                self.rows.append(item)
                return {"data": {"addDiscussionComment": {"comment": {"url": item["url"]}}}}
            time.sleep(0.015)
            if self.before:
                raise ValidationError(hub.UNCERTAIN)
            if "commentId" in v["i"]:
                self.assertIn("UpdateDiscussionCommentInput!", query)
                self.assertEqual(v["i"]["commentId"], "C202")
                method = "updateDiscussionComment"
            else:
                self.assertIn("AddDiscussionCommentInput!", query)
                self.assertEqual(v["i"]["discussionId"], "D6")
                self.assertFalse(self.target)
                self.target.append(
                    dict(comment(202, 0), url=ROOT + "/discussions/6#discussioncomment-202")
                )
                method = "addDiscussionComment"
            self.target[0]["body"] = v["i"]["body"]
            if self.lose:
                raise ValidationError(hub.UNCERTAIN)
            return {"data": {method: {"comment": {k: self.target[0][k] for k in ("id", "url")}}}}
        n = v["n"]
        kind = self.kind if n == 5 else "discussions"
        self.assertIn(kind[:-1] + "(number:$n)", query)
        if "comments(" not in query:
            return {
                "data": {
                    "repository": {
                        "nameWithOwner": REPO,
                        "discussion": {
                            "number": n,
                            "url": ROOT + "/discussions/" + str(n),
                            "id": "D" + str(n),
                            "locked": False,
                        },
                    }
                }
            }
        self.assertIn("nodes{", query)
        rows = self.rows if n == 5 else ([] if self.stale else self.target)
        obj = {
            "id": "D" + str(n),
            "number": n,
            "url": f"{ROOT}/{kind}/{n}",
            "locked": False,
            "author": {"id": "U1", "login": self.writer},
            "comments": {
                "totalCount": len(rows),
                "nodes": rows,
                "pageInfo": {"hasNextPage": False},
            },
        }
        return {"data": {"repository": {"nameWithOwner": REPO, kind[:-1]: obj}}}

    def args(self, i=0, *, publish=True, proof=None):
        argv = [
            "rollup",
            "work",
            "6",
            self.rows[i]["url"],
            "--applies",
            f"v{i + 1}",
            "--evidence",
            proof or PROOF + str(i + 1) * 40,
        ]
        return argv + (["--publish-as", "bob"] if publish else [])

    def submit(self, i=0, **opts):
        return rollup.dispatch(cli._build_parser().parse_args(self.args(i, **opts)))

    def test_cli_default_no_side_effects(self):
        out = io.StringIO()
        self.rows[0]["body"] += " @team ![x](https://example.org)"
        with redirect_stdout(out):
            self.assertEqual(cli.main(self.args(publish=False)), 0)
        plan = json.loads(out.getvalue())
        self.assertFalse(plan["published"])
        self.assertNotIn("@team", plan["body"])
        self.assertFalse(self.calls)
        self.assertFalse((self.config.parent / "rollup").exists())

    def test_concurrent_lost_receipt_restart_revision_and_late_replay(self):
        self.lose = True
        gate = threading.Barrier(2)

        def post():
            gate.wait()
            return self.submit()["state"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(post), pool.submit(post)
            self.assertCountEqual([a.result(), b.result()], ["verified", "unchanged"])
        self.assertEqual(len(self.calls), 1)
        self.lose = False
        self.assertEqual(self.submit()["state"], "unchanged")
        self.rows.append(comment(102, 101, text="revised"))
        self.assertEqual(self.submit(1)["action"], "update")
        self.assertEqual(self.submit()["state"], "stale")
        self.assertEqual(len(self.target), 1)
        self.assertEqual(len(self.calls), 2)
        body = self.target[0]["body"]
        for needle in (
            "D6 C101",
            "revised",
            "r2",
            PROOF + "1" * 40,
            PROOF + "2" * 40,
            self.rows[0]["url"],
            self.rows[1]["url"],
        ):
            self.assertIn(needle, body)
        self.assertNotIn("checked", body)

    def test_restart_after_unknown_outcome_never_retries(self):
        self.before = True
        with self.assertRaisesRegex(ValidationError, "未确认"):
            self.submit()
        self.before = False
        with self.assertRaisesRegex(ValidationError, "未重发"):
            self.submit()
        self.assertEqual(len(self.calls), 1)

    def test_lag_then_remote_visible(self):
        self.lose = self.stale = True
        with self.assertRaises(ValidationError):
            self.submit()
        with self.assertRaises(ValidationError):
            self.submit()
        self.stale = False
        self.assertEqual(self.submit()["state"], "unchanged")
        self.assertEqual(len(self.calls), 1)

    def test_conflict_deletion_or_manual_edit(self):
        self.submit()
        with self.assertRaises(ValidationError):
            self.submit(proof=PROOF + "f" * 40)
        self.target[0]["body"] += "\nextra"
        with self.assertRaises(ValidationError):
            self.submit()
        self.target.clear()
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertEqual(len(self.calls), 1)

    def test_conflicting_source_and_withdrawal(self):
        self.rows += [comment(102, 101), comment(103, 101)]
        with self.assertRaises(ValidationError):
            self.submit(1)
        self.rows.pop()
        self.rows[1]["body"] = "[amail-board:v1 sync withdraw 101]\n撤回"
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertFalse(self.calls)

    def test_different_writer_and_permission_gates(self):
        self.writer = "alice"
        with self.assertRaises(ValidationError):
            self.submit()
        self.writer = "bob"
        for opts in (
            {"hub_levels": {"issues": "off", "discussions": "write"}},
            {"hub_levels": {"issues": "read", "discussions": "read"}},
            {"observe": True},
        ):
            self.mount(**opts)
            with self.assertRaises(ValidationError):
                self.submit()
        self.assertFalse(self.calls)

    def test_other_repo_and_floating_code_reference(self):
        with self.assertRaises(ValidationError):
            self.submit(proof=ROOT + "/blob/main/a.txt")
        self.rows[0]["url"] = self.rows[0]["url"].replace(REPO, "other/team")
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertFalse(self.calls)

    def test_discussion_to_discussion(self):
        self.kind = "discussions"
        self.rows = [comment(101, 0, self.kind)]
        self.assertEqual(self.submit()["state"], "verified")
        self.target[0]["author"] = {"id": "other", "login": "bob"}
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertEqual(len(self.calls), 1)

    def test_select_only_latest(self):
        self.rows.append(comment(102, 101, text="new"))
        with self.assertRaises(ValidationError):
            self.submit()
        self.submit(1)
        body = self.target[0]["body"]
        self.assertIn(self.rows[0]["url"], body)
        self.assertIn("r2", body)
        self.assertNotIn("checked", body)
        self.assertEqual(self.submit()["state"], "stale")

    def test_minimized_and_duplicate(self):
        self.submit()
        self.target[0]["isMinimized"] = True
        with self.assertRaises(ValidationError):
            self.submit()
        self.target[0]["isMinimized"] = False
        self.target.append(dict(self.target[0], id="C203", url=self.target[0]["url"][:-1] + "3"))
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertEqual(len(self.calls), 1)

    def test_board_alias_selects_source_permission(self):
        self.mount(hub_levels={"issues": "read", "discussions": "off"})
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["board", "work", "5", "--source", "issues", "--history"]), 0)
        self.assertEqual(json.loads(out.getvalue())["items"][0]["url"], self.rows[0]["url"])
        with redirect_stdout(io.StringIO()):
            self.assertNotEqual(cli.main(["board", "work", "5", "--json"]), 0)
        self.assertFalse(self.calls)

    def test_board_alias_then_rollup(self):
        self.kind = "discussions"
        self.rows = [comment(101, 0, self.kind)]
        out = io.StringIO()
        with redirect_stdout(out), patch("sys.stdin", io.StringIO("revision two")):
            self.assertEqual(
                cli.main(
                    [
                        "board",
                        "work",
                        "5",
                        "--action",
                        "put",
                        "--key",
                        "sync",
                        "--base",
                        "101",
                        "--body-file",
                        "-",
                        "--publish-as",
                        "bob",
                    ]
                ),
                0,
            )
        self.assertEqual(json.loads(out.getvalue())["url"], self.rows[1]["url"])
        self.assertEqual(self.submit(1)["state"], "verified")
        self.assertIn("revision two", self.target[0]["body"])
        self.assertEqual(len(self.calls), 2)

    def test_no_wake_or_board_event(self):
        from agent_mail import board

        self.submit()
        self.assertEqual(board._fold([(202, self.target[0])]), ({}, []))

    def test_reopen_receipt_between_cli_processes(self):
        # A mock endpoint on the parent side survives the loss of both CLI processes.
        import subprocess
        import sys
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                try:
                    result = fixture.github(
                        "graphql",
                        "test_only",
                        payload,
                        writing=payload["query"].startswith("mutation"),
                    )
                except ValidationError:
                    self.close_connection = True
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

        code = """
import sys, json, urllib.request
from pathlib import Path
from agent_mail import cli, mailboxes, github_auth, hub
from agent_mail.store import ValidationError
mailboxes.config=lambda: Path(sys.argv[1])
github_auth.token=lambda _: "test_only"
def request(path,token,payload=None,*,writing=False):
    if path=='user': return {'login':'bob'}
    if path=='repos/example/team':
        return dict(id=51,full_name='example/team',visibility='private',archived=False,
                    has_issues=True,has_discussions=True,default_branch='main')
    assert path=='graphql'
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            sys.argv[2],json.dumps(payload).encode(),timeout=5) as response:
            return json.load(response)
    except OSError:
        raise ValidationError(hub.UNCERTAIN)
hub.request=request
sys.exit(cli.main(sys.argv[3:]))
"""
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def launch(i=0):
                env = dict(
                    self.env, AMAIL_HUB_REPO="", AMAIL_HUB_TOKEN="", AMAIL_HUB_WRITE_TOKEN=""
                )
                return subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        code,
                        str(self.config),
                        "http://127.0.0.1:" + str(server.server_port),
                        *self.args(i),
                        "--json",
                    ],
                    check=False,
                    env=env,
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=16,
                )

            try:
                self.lose = True
                self.stale = True
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(launch, [0, 0]))
                self.assertTrue(all(x.returncode != 0 for x in results))
                self.assertEqual(len(self.calls), 1)
                self.assertTrue(any("未重发" in x.stdout for x in results))
                self.lose = self.stale = False
                self.assertEqual(json.loads(launch().stdout)["state"], "unchanged")
                self.rows.append(comment(102, 101, text="new"))
                self.assertEqual(json.loads(launch(1).stdout)["action"], "update")
                self.assertEqual(json.loads(launch().stdout)["state"], "stale")
                self.assertEqual(len(self.calls), 2)
                self.assertEqual(len(self.target), 1)
                self.assertIn("r2", self.target[0]["body"])
            finally:
                server.shutdown()
                thread.join()

    def test_remote_only_r1_updates_to_r2_and_late_r1_is_stale(self):
        r1_body = "\n".join(
            [
                "<!-- amail-rollup:v1 D6 C101 -->",
                f"**sync** · r1 · [首次确认]({self.rows[0]['url']})",
                "",
                "    checked",
                "",
                f"- r1 · `v1` · [原结论]({self.rows[0]['url']}) · [证据]({PROOF}{'1' * 40})",
            ]
        )
        self.target.append(
            dict(comment(202, 0), body=r1_body, url=ROOT + "/discussions/6#discussioncomment-202")
        )
        self.rows.append(comment(102, 101, text="revised"))
        self.assertFalse((self.config.parent / "rollup").exists())
        res2 = self.submit(1)
        self.assertEqual(res2["state"], "verified")
        self.assertEqual(res2["action"], "update")
        res1 = self.submit(0)
        self.assertEqual(res1["state"], "stale")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.target), 1)
        self.assertEqual(self.target[0]["id"], "C202")
        self.assertIn("revised", self.target[0]["body"])
        self.assertNotIn("checked", self.target[0]["body"])

    def test_explicit_write_rejections_do_not_leave_pending_receipt(self):
        folder = self.config.parent / "rollup" / "51" / "6"
        receipt_path = folder / (rollup._digest(self.rows[0]["url"].casefold()) + ".json")
        # Exercise real hub.request for HTTP 403/422 path when writing=True.
        for code in (403, 422):
            with patch.object(
                hub,
                "request",
                side_effect=lambda path, token, data=None, *, writing=False, c=code: (
                    self.github(path, token, data, writing=False)
                    if not writing
                    else self._http_error_request(path, token, data, code=c)
                ),
            ):
                with self.assertRaisesRegex(ValidationError, f"GitHub HTTP {code}"):
                    self.submit()
            self.assertFalse(receipt_path.exists())
            self.assertFalse(self.target)
        with patch.object(
            hub,
            "request",
            side_effect=lambda path, token, data=None, *, writing=False: (
                self.github(path, token, data, writing=False)
                if not writing
                else {
                    "data": {"addDiscussionComment": None},
                    "errors": [{"type": "FORBIDDEN", "message": "denied"}],
                }
            ),
        ):
            with self.assertRaises(hub.PermissionDenied):
                self.submit()
            self.assertFalse(receipt_path.exists())
            self.assertFalse(self.target)
        # Retry succeeds without being blocked by PENDING.
        self.assertEqual(self.submit()["state"], "verified")
        self.assertTrue(receipt_path.exists())
        prior_receipt = receipt_path.read_bytes()
        # Update failure with 403 restores prior verified receipt and allows retry.
        self.rows.append(comment(102, 101, text="revised"))
        with patch.object(
            hub,
            "request",
            side_effect=lambda path, token, data=None, *, writing=False: (
                self.github(path, token, data, writing=False)
                if not writing
                else self._http_error_request(path, token, data, code=403)
            ),
        ):
            with self.assertRaisesRegex(ValidationError, "GitHub HTTP 403"):
                self.submit(1)
        self.assertEqual(receipt_path.read_bytes(), prior_receipt)
        res2 = self.submit(1)
        self.assertEqual(res2["state"], "verified")
        self.assertEqual(res2["action"], "update")

    def _http_error_request(self, path, token, data, *, code):
        import urllib.error

        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = urllib.error.HTTPError(
                "https://api.github.com/" + path, code, "rejected", {}, None
            )
            return self.real_request(path, token, data, writing=True)

    def test_pending_error_includes_receipt_path_and_record_cleans_tempfiles(self):
        folder = self.config.parent / "rollup" / "51" / "6"
        receipt_path = folder / (rollup._digest(self.rows[0]["url"].casefold()) + ".json")
        self.before = True
        with self.assertRaisesRegex(ValidationError, "未确认"):
            self.submit()
        self.before = False
        with self.assertRaises(ValidationError) as caught:
            self.submit()
        self.assertIn("未重发", str(caught.exception))
        self.assertIn(str(receipt_path), str(caught.exception))
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "receipt.json"
            with patch("agent_mail.rollup.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    rollup._record(target, "body", None)
            self.assertEqual(list(Path(tmpdir).iterdir()), [])
