"""Real keys, two independent mailbox homes and a bare Git remote; no network or LLM."""

import base64
import io
import json
import os
import textwrap
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from agent_mail import cli, team_client, team_live
from agent_mail import mailboxes as mb
from agent_mail import room_git as git
from agent_mail import room_live as live
from agent_mail.store import ValidationError
from tests import test_team_live as fixture

URL = "https://github.com/owner/repo/issues/7"
LINK = URL + "#issuecomment-123"
CC = "cc@bob"
CDX = "codex@alice"
BODY = f"/amail {CDX} from {CC}\nHow much is 9 times 3?"


class AgentRooms(unittest.TestCase):
    register = fixture.Live.register

    def bob(self):
        return patch.dict(os.environ, HOME=str(self.root / "two"))

    def setUp(self):
        fixture.Live.setUp(self)
        with self.bob(), patch.object(team_client, "github_user", return_value="bob"):
            team_client.mount(
                "peer",
                "owner/repo",
                1,
                "bob",
                self.box["store_id"],
                agents=[{"name": "cc"}, {"name": "agy"}],
                local=["cc", "agy"],
            )
            self.peer = mb.get("peer")
        team_client.refresh("work")
        self.register(CC)

    def command(self, alias, *args, body=""):
        out = io.StringIO()
        with redirect_stdout(out), patch("sys.stdin", io.StringIO(body)):
            self.assertEqual(cli.main(["--mailbox", alias, "room", *args, "--json"]), 0)
        return json.loads(out.getvalue())

    def test_two_homes_signed_agent_ping_and_replay(self):
        v1 = git.Feed(self.box)
        legacy = v1.publish()["commit"]
        self.assertEqual(
            self.command("work", "--install-agent-action")["state"], "installed"
        )
        self.command("work", URL, "--subscribe", "--client", "cli", "--wake", "live", "--allow", CC)
        self.command("work", URL[:-1] + "8", "--subscribe")
        with self.bob():
            args = ["peer", LINK, "--from", CC, "--ping", CDX]
            self.assertEqual(self.command(*args, body=BODY)["state"], "requested")
            self.assertEqual(self.command(*args, body=BODY)["state"], "existing")
        feed = git.Feed(self.box, True)
        base = feed.fetch()
        r = json.loads(feed.git("show", base + ":request.json"))
        self.assertEqual(r["sender"], CC)
        with patch.object(team_live, "_model", return_value="27") as model:
            self.assertEqual(live.scan(self.box)["results"], {})
            model.assert_not_called()
            value = git.encode({"request": r, "body": BODY})
            sha = feed.git("hash-object", "-w", "--stdin", data=value)
            feed.git("read-tree", base)
            feed.git(
                "update-index", "--add", "--cacheinfo", "100644", sha, "ready/123.json"
            )
            head = feed.git(
                "commit-tree", feed.git("write-tree"), "-p", base, "-m", "fixture"
            )
            feed.git("push", feed.url, head + ":" + git.AGENT_BRANCH)
            self.assertEqual(live.scan(self.box)["results"], {"draft": 1})
            self.assertEqual(live.scan(self.box)["results"], {})
            self.assertEqual(
                live.consume(self.box, {"request": r, "body": BODY}, 123), "duplicate"
            )
            self.assertEqual(model.call_count, 1)
            self.assertEqual(model.call_args.args[1][0]["body"], BODY.splitlines()[1])
        self.assertEqual(v1.fetch(), legacy)
        self.assertEqual(live.local(URL, "signals", CDX)["signals"][0]["answer"], "27")

    def test_denied_identity_or_scope(self):
        for sender, target in [
            (CC, CDX),
            ("all@all", CDX),
            (CDX, CDX),
            (CDX, "human@bob"),
            ("no@alice", CC),
            (CDX, "unknown@bob"),
            (CDX, "agents@all"),
        ]:
            with self.assertRaises(ValidationError):
                git.signed(
                    self.box,
                    LINK,
                    target,
                    f"/amail {target} from {sender}\nquestion?",
                    sender,
                )
        with self.assertRaises(ValidationError):
            git.signed(self.box, LINK, CC, f"/amail {CC}\nquestion?", CDX)
        with self.assertRaises(ValidationError):
            live.subscription(self.box, URL, "subscribe", "live", "*", client="cli")
        with self.assertRaises(ValidationError):
            live.local(URL, "subscribe", CC)
        with self.assertRaises(ValidationError):
            live.subscription(self.box, URL, "subscribe", "live", "agy@bob", client="cli")
        live.subscription(self.box, URL, "subscribe", "live", CC, client="cli")
        with self.bob():
            other = BODY.replace(CC, "agy@bob")
            req = git.signed(self.peer, LINK, CDX, other, "agy@bob")
            ok = git.signed(self.peer, LINK, CDX, BODY, CC)
        with patch.object(team_live, "_model") as model:
            self.assertEqual(
                live.consume(self.box, {"request": req, "body": other}, 123), "inactive"
            )
            with self.assertRaises(ValidationError):
                live.consume(self.box, {"request": ok, "body": BODY + " edited"}, 123)
            with self.assertRaises(ValidationError):
                git.verify(
                    self.box,
                    {"request": dict(ok, signature=req["signature"]), "body": BODY},
                    123,
                )
            model.assert_not_called()

    def test_claude_and_agy_are_opt_in_draft_only(self):
        for target, session, adapter in [
            (CC, "claude:sonnet", "_model_claude"),
            ("agy@bob", "agy", "_model_agy"),
        ]:
            with self.bob():
                if target != CC:
                    fixture.td.register(
                        self.peer,
                        target,
                        "agy",
                        "agy-live",
                        live_peer=[CDX],
                        client="cli", live_model="test",
                    )
                with self.assertRaises(ValidationError):
                    live.subscription(self.peer, URL, "subscribe", "live", CDX, target, client="cli")
                self.command(
                    "peer",
                    URL,
                    "--as",
                    target,
                    "--subscribe",
                    "--client", "cli", "--wake",
                    session,
                    "--allow",
                    CDX,
                )
            cid = 123 if target == CC else 124
            body = f"/amail {target} from {CDX}\n6 times 2?"
            request = git.signed(
                self.box, URL + "#issuecomment-" + str(cid), target, body, CDX
            )
            with (
                self.bob(),
                patch.object(team_live, adapter, return_value="12") as model,
            ):
                event = {"request": request, "body": body}
                self.assertEqual(live.consume(self.peer, event, cid), "draft")
                self.assertEqual(live.consume(self.peer, event, cid), "duplicate")
                self.assertEqual(model.call_count, 1)
                self.assertEqual(
                    live.local(URL, "signals", target)["signals"][0]["answer"], "12"
                )
                self.assertEqual(live.local(URL, "unsubscribe", target)["mode"], "off")

    def test_claude_invocation_is_confined(self):
        result = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "num_turns": 1,
            "result": json.dumps({"answer": "yes"}),
        }
        with (
            patch.dict(os.environ, ANTHROPIC_API_KEY="fixture", SECRET_NOT_FOR_CLI="x"),
            patch("shutil.which", return_value="/fake/claude"),
            patch("subprocess.run") as run,
        ):
            run.return_value.stdout = json.dumps(result)
            rows = [{"speaker": "peer", "body": "test question", "subject": ""}]
            self.assertEqual(team_live._model_claude("sonnet", rows), "yes")
            argv = run.call_args.args[0]
            self.assertNotIn("test question", str(argv))
            self.assertIn("--bare", argv)
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            self.assertNotIn("SECRET_NOT_FOR_CLI", run.call_args.kwargs["env"])
            run.return_value.stdout = json.dumps(dict(result, num_turns=2))
            with self.assertRaises(ValidationError):
                team_live._model_claude("sonnet", rows)

    def test_action_binds_actor_role_target_and_original_comment(self):
        import datetime
        from contextlib import redirect_stdout

        with self.bob():
            request = git.signed(self.peer, LINK, CDX, BODY, CC)
        payload = base64.b64encode(git.encode(request)).decode()
        author = {"type": "User", "login": "bob"}
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
        comment = {
            "body": BODY,
            "user": author,
            "issue_url": "https://api.github.com/repos/owner/repo/issues/7",
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        writes = []

        def respond(req, timeout):
            if req.method == "PUT":
                self.assertTrue(req.full_url.endswith("/contents/ready/123.json"))
                writes.append(json.loads(req.data))
                data = {}
            elif "/contents/request.json" in req.full_url:
                data = {"type": "file", "size": 400, "content": payload}
            elif req.full_url.endswith("/issues/7"):
                data = {"state": "open", "locked": False, "url": comment["issue_url"]}
            else:
                self.assertTrue(req.full_url.endswith("/issues/comments/123"))
                data = comment
            r = io.BytesIO(git.encode(data))
            r.geturl = lambda: req.full_url
            return r

        code = textwrap.dedent(git.AGENT_WORKFLOW.decode().split("run: |\n", 1)[1])
        env = {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_REPOSITORY_ID": "1",
            "GITHUB_ACTOR": "bob",
            "GITHUB_SHA": "head",
            "GH_TOKEN": "fixture",
            "GITHUB_RUN_ID": "0",
        }
        with (
            patch.dict(os.environ, env),
            patch("urllib.request.urlopen", respond),
            redirect_stdout(io.StringIO()),
        ):
            exec(code, {})  # noqa: S102 - bundled action only, HTTP mocked
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0]["branch"], "amail-room-v2")
            data = json.loads(base64.b64decode(writes[0]["content"]))
            self.assertEqual(git.verify(self.box, data, 123), "How much is 9 times 3?")
            with (
                patch.dict(os.environ, GITHUB_ACTOR="alice"),
                self.assertRaises(AssertionError),
            ):
                exec(code, {})  # noqa: S102 - bundled action only, HTTP mocked
            for bad in (
                {"body": BODY.replace(CC, "agy@bob")},
                {"updated_at": "edited"},
                {"user": dict(author, login="eve")},
            ):
                with patch.dict(comment, bad), self.assertRaises(SystemExit):
                    exec(code, {})  # noqa: S102 - bundled action only, HTTP mocked
            self.assertEqual(len(writes), 1)

    def test_new_sender_cannot_wake_old_subscriptions_or_inherit_a_grant(self):
        self.register("human@alice")
        live.subscription(self.box, URL, "subscribe", "live", "human@alice", client="cli")
        with self.bob():
            request = git.signed(self.peer, LINK, CDX, BODY, CC)
        with patch.object(team_live, "_model") as model:
            event = {"request": request, "body": BODY}
            self.assertEqual(live.consume(self.box, event, 123), "inactive")
            self.register(CC)
            live.subscription(self.box, URL, "subscribe", "live", CC, client="cli")
            self.assertEqual(live.consume(self.box, event, 123), "inactive")
            self.command("work", URL, "--subscribe", "--allow", CC)
            with self.bob():
                event["request"] = git.signed(self.peer, LINK, CDX, BODY, CC)
            self.assertEqual(live.consume(self.box, event, 123), "silent")
            model.assert_not_called()

    def test_mixed_rollout_still_scans_healthy_branch(self):
        self.command("work", URL, "--subscribe", "--allow", CC)
        self.command("work", URL[:-1] + "8", "--subscribe")
        one = git.Feed(self.box).publish()
        result = live.scan(self.box)
        self.assertEqual(result["heads"], {"v1": one["commit"]})
        self.assertTrue(result["errors"][0].startswith("v2:"))
