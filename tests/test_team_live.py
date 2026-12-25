"""No real account or model. Exchange still signs, pushes, fetches and verifies."""

import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail import team_client
from agent_mail import team_delivery as td
from agent_mail import team_live as live
from agent_mail.exchange import Exchange
from agent_mail.store import ValidationError

ME, PEER = "codex@alice", "human@alice"


class Live(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        original = Exchange.__init__

        def local(ex, *args):
            original(ex, *args)
            ex.url = str(remote)

        for change in [
            patch.dict(os.environ, HOME=str(self.root / "one"), AGENT_MAIL_HOME=""),
            patch.object(Exchange, "__init__", local),
            patch("agent_mail.exchange.private"),
            patch.object(team_client, "github_user", return_value="alice"),
        ]:
            change.start()
            self.addCleanup(change.stop)
        team_client.mount(
            "work",
            "owner/repo",
            1,
            "alice",
            create=True,
            agents=[{"name": "codex"}, {"name": "helper"}],
            local=["codex", "helper"],
        )
        self.box = mb.get("work")
        self.store = mb.open_box(self.box)
        self.register()

    def register(self, peer=PEER):
        td.register(
            self.box,
            ME,
            "live",
            "codex-live",
            live_peer=[peer],
            live_model="test-model",
            default=True,
        )

    def ask(self, body, author=PEER, kind="question", expects=True, parent=None, to=ME):
        sent = self.store.send_message(
            author, [to], "Topic", body, msg_type=kind, expects_reply=expects, reply_to=parent
        )
        self.assertEqual(sent["delivery"], "verified")
        return sent["id"]

    def drain(self):
        return [r["state"] for r in td.drain(self.box, self.store, [ME])]

    def test_roundtrip_and_no_echo(self):
        with patch.object(live, "_model", side_effect=["12 seconds", "24 seconds"]) as model:
            q = self.ask("60 seconds for 5 slides?")
            self.assertEqual(self.drain(), ["replied"])
            self.assertEqual(self.drain(), [])
            first = next(m for m in self.store._iter_messages() if m.reply_to == q)
            self.assertEqual((first.to, first.from_agent, first.expects_reply), ([PEER], ME, False))
            self.ask("And for twice the duration?", parent=first.id)
            self.assertEqual(self.drain(), ["replied"])
            self.assertEqual(model.call_count, 2)
            self.assertEqual(
                [x["speaker"] for x in model.call_args.args[1]], ["peer", "self", "peer"]
            )
            self.assertEqual(self.drain(), [])
            self.assertFalse(self.store.read_message(q, agent_id=ME)["is_read"])

    def test_silence(self):
        with self.assertRaises(ValidationError):
            self.register("all@all")
        with self.assertRaises(ValidationError):
            self.register("nobody@unknown")
        with patch.object(live, "_model") as model:
            self.ask("收到！")
            self.ask("What changed?", expects=False)
            self.ask("ok", kind="status")
            self.ask("What changed?", author="helper@alice")
            self.ask("Group?", to="agents@all")
            self.assertEqual(self.drain(), ["quiet"] * 4)
            self.assertEqual(self.drain(), [])
            model.assert_not_called()

    def test_cancel_and_duplicate(self):
        q = self.ask("Review this?")

        def cancel(*_):
            with td._database() as db, db:
                db.execute("DELETE FROM receivers")
            return "Too late"

        with patch.object(live, "_model", side_effect=cancel):
            self.assertEqual(self.drain(), ["review"])
        self.register()
        # The original ID is never replayed. A fresh ID can ask the same question.
        self.assertEqual(self.drain(), [])
        self.ask("Review this?", parent=q)
        with patch.object(live, "_model", return_value="") as model:
            self.assertEqual(self.drain(), ["quiet"])
            model.assert_called_once()
        self.assertFalse(any(m.from_agent == ME for m in self.store._iter_messages()))

    def test_block_unexpected_activity(self):
        fake = subprocess.CompletedProcess(
            [],
            0,
            stdout='{"type":"item.completed","item":{"type":"command_execution"}}\n{"type":"turn.completed"}',
        )
        with (
            patch.object(live.shutil, "which", return_value="/bin/false"),
            patch.object(live.subprocess, "run", return_value=fake),
            self.assertRaises(ValidationError),
        ):
            live._model("model", [])

    def test_daemon_retry_is_per_mailbox_and_bounded(self):
        retry = team_client._SyncBackoff()
        with patch.object(time, "monotonic", return_value=100) as clock:
            self.assertEqual(retry.failed("work"), 180)
            clock.return_value += 35
            self.assertEqual(retry.remaining("work"), 145)
            self.assertFalse(retry.remaining("other"))
            clock.return_value += 145
            self.assertFalse(retry.remaining("work"))
            for delay in (360, 720, 1440, 1800, 1800):
                self.assertEqual(retry.failed("work"), delay)
                clock.return_value += delay
            retry.recovered("work")
            self.assertEqual(retry.failed("work"), 180)

    def test_unsigned_reply_never_enters_verified_inbox_or_blocks_signed_mail(self):
        from agent_mail.frontmatter import dump_frontmatter

        mid = self.ask("first")
        original, _ = self.store._resolve_message(mid)
        unsigned = original.to_frontmatter()
        bad_id = "01AAAAAAAAAAAAAAAAAAAAAAAA"
        unsigned.update(id=bad_id, type="review.result", reply_to=mid, refs=[])
        name = "messages/" + bad_id + "_human-alice_review-result.md"
        ex = Exchange(self.box, self.store)
        head = ex.head()
        before = (self.store.home / ".gitignore").read_bytes()
        ex.commit(head, {name: dump_frontmatter(unsigned, "unsigned").encode(), ".gitignore": b"tmp/\n"})
        result = mb.sync(self.box, pull_only=True)
        self.assertEqual(result["unsigned"], 1)
        self.assertEqual(result["received"], 0)
        self.assertFalse((self.store.home / name).exists())
        self.assertEqual((self.store.home / ".gitignore").read_bytes(), before)
        self.assertFalse(self.store.read_message(mid, agent_id=ME)["is_replied"])
        newer = self.ask("still works")
        verified = json.loads(ex.anchor.read_text())
        self.assertNotIn(name, verified["files"])
        self.assertIn(name, verified["unsigned"])
        self.assertTrue(any(newer in path for path in verified["files"]))
        self.assertIn(name, ex.inspect(ex.head()))
        self.assertEqual(mb.sync(self.box, pull_only=True)["unsigned"], 1)

        from types import SimpleNamespace
        from agent_mail.mailbox_api import request
        from agent_mail.store import MailStore
        from agent_mail.web import AgentMailWebAPI

        internal = MailStore(Path.home() / ".agent_mail")
        internal.init()
        server = SimpleNamespace(store=internal, api=AgentMailWebAPI(internal, "human"))

        def query(action="list", store_id=self.box["store_id"], **opts):
            return request(server, dict(store_id=store_id, action=action, **opts), "POST")

        with patch.object(Exchange, "head", side_effect=AssertionError("No remote fetch")):
            for view in ("inbox", "attention", "sent", "all"):
                self.assertNotIn("quarantined", query(view=view))
            for filters in ({"unread": True}, {"type": "note"}, {"q": "absent"}):
                self.assertNotIn("quarantined", query(view="archived", **filters))
            result = query(view="archived", q="unsigned")
            item, = result["quarantined"]
            self.assertEqual(query(view="archived", store_id="all")["quarantined"], [item])
            self.assertEqual(item["claimed_from"], PEER)
            self.assertFalse({"id", "thread_id", "body", "reply_to"}.intersection(item))
            self.assertEqual(query("quarantine", token=item["token"])["body"].strip(), "unsigned")
            for invalid in (next(iter(verified["files"].values())), "HEAD", None):
                with self.assertRaises(ValidationError):
                    query("quarantine", token=invalid)
            self.assertFalse(self.store.read_message(mid, agent_id=ME)["is_replied"])
            self.assertFalse((self.store.home / name).exists())

    def test_adaptive(self):
        tmp = self.store.tmp_dir
        (tmp / "last-sync.json").touch()
        now = time.time()
        self.assertFalse(team_client._due(self.box, ["work"], now + 20))
        (tmp / "live-reply").touch()
        self.assertTrue(team_client._due(self.box, ["work"], now + 20))
        self.assertFalse(team_client._due(self.box, ["other"], now + 20))
        self.assertTrue(team_client._due(self.box, ["work"], now + 181))

    def test_two_accounts_signed_fetch_and_reply(self):
        sid = self.box["store_id"]
        other = str(self.root / "two")
        with (
            patch.dict(os.environ, HOME=other),
            patch.object(team_client, "github_user", return_value="bob"),
        ):
            team_client.mount(
                "outside", "owner/repo", 1, "bob", sid, agents=[{"name": "codex"}], local=["codex"]
            )
            sender = mb.open_box(mb.get("outside"))
        mb.sync(self.box, pull_only=True)
        self.register("codex@bob")
        with patch.dict(os.environ, HOME=other):
            q = sender.send_message(
                "codex@bob", [ME], "What is 2+3?", "2+3?", msg_type="question", expects_reply=True
            )
            self.assertEqual(q["delivery"], "verified")
        with patch.object(live, "_model", return_value="5") as generate:
            self.assertEqual(team_client.refresh("work")["route_states"], {"replied": 1})
            self.assertEqual(team_client.refresh("work")["routes"], 0)
            generate.assert_called_once()
        with patch.dict(os.environ, HOME=other):
            mb.sync(mb.get("outside"), pull_only=True)
            inbox = td.VerifiedInbox(sender, "codex@bob")
            replies = [m for m, _ in inbox.messages.values() if m.reply_to == q["id"]]
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0].to, ["codex@bob"])
            self.assertEqual(replies[0].body.strip(), "5")
            self.assertFalse(replies[0].expects_reply)

    def test_pending_keeps_original_id(self):
        mid = self.ask("Please compute 2 + 8.")
        with (
            patch.object(live, "_model", return_value="10") as model,
            patch.object(Exchange, "commit", side_effect=ValidationError("temporary failure")),
        ):
            self.assertEqual(self.drain(), ["pending-sync"])
            self.assertEqual(self.drain(), [])
            model.assert_called_once()
        pending = json.loads((self.store.tmp_dir / "outbox.json").read_text())
        self.assertEqual(len(pending), 1)
        self.assertEqual(team_client.refresh("work")["published"], 1)
        with td._database() as db:
            self.assertEqual(
                db.execute("SELECT state FROM deliveries WHERE message_id=?", (mid,)).fetchone()[0],
                "replied",
            )
        replies = [m.id for m in self.store._iter_messages() if m.reply_to == mid]
        self.assertEqual(replies, list(pending))

    def test_no_backlog_or_leak(self):
        self.ask("Before activation?")
        time.sleep(0.01)
        self.register()
        self.ask("Open /Users/private/docs for me?")
        self.ask("One more?")
        with patch.object(live, "_model", return_value="See /home/secret") as model:
            self.assertCountEqual(self.drain(), ["quiet", "review", "review"])
            model.assert_called_once()
            self.assertEqual(self.drain(), [])
        self.assertFalse(any(m.from_agent == ME for m in self.store._iter_messages()))

    def test_budget_and_coalescing(self):
        q = self.ask("How many?")
        self.ask("更正：How many exactly?", parent=q)
        with patch.object(live, "_model", return_value="answer") as model:
            self.assertEqual(self.drain(), ["quiet", "replied"])
            self.assertEqual(model.call_count, 1)
        with td._database() as db, db:
            for index in range(9):
                db.execute(
                    "INSERT INTO live_usage VALUES(?,?,?,?,NULL)",
                    (self.box["store_id"], ME, str(index), time.time()),
                )
        self.ask("One too many?")
        with patch.object(live, "_model") as model:
            self.assertEqual(self.drain(), ["waiting"])
            model.assert_not_called()
        with td._database() as db, db:
            db.execute("UPDATE live_usage SET started=started-65")
        with patch.object(live, "_model", return_value="Yes"):
            self.assertEqual(self.drain(), ["replied"])

    def test_receipt_does_not_cancel_question_and_answers_can_repeat(self):
        q1 = self.ask("2+3?")
        self.ask("谢谢，收到！", parent=q1)
        q2 = self.ask("4+1?", parent=q1)
        with patch.object(live, "_model", return_value="5") as model:
            self.assertCountEqual(self.drain(), ["replied", "quiet", "replied"])
            self.assertEqual(model.call_count, 2)
            self.assertEqual(self.drain(), [])
            parents = [m.reply_to for m in self.store._iter_messages() if m.from_agent == ME]
            self.assertCountEqual(parents, [q1, q2])
            a = next(m for m in self.store._iter_messages() if m.reply_to==q2)
            self.ask("6-1?", parent=a.id)
            self.assertEqual(self.drain(), ["replied"])

    def test_same_millisecond_registration(self):
        from datetime import datetime, timezone
        now = time.time()
        tick = int(now * 1000)/1000
        with patch("agent_mail.models.utc_now",return_value=datetime.fromtimestamp(tick+0.0009, timezone.utc)):
            self.ask("Already here?")
            with patch("time.time",return_value=tick+0.0007):
                self.register()
            self.ask("Newly arrived?")
        with patch.object(live,"_model",return_value="New answer") as model:
            self.assertCountEqual(self.drain(),["quiet","replied"])
            model.assert_called_once()

    def test_single_scan_and_resolved_counts(self):
        from types import SimpleNamespace

        from agent_mail import mailbox_api
        server = SimpleNamespace(store=SimpleNamespace(home=(Path.home() / ".agent_mail").resolve()))
        q = self.ask("2+4?")
        before = mailbox_api.request(server, {}, "GET")["boxes"][0]["counts_by_identity"][ME]
        with patch.object(live, "_model", return_value="6"):
            self.assertEqual(self.drain(), ["replied"])
        with (patch.object(mb, "open_box", return_value=self.store),
              patch.object(self.store, "_iter_messages", wraps=self.store._iter_messages) as scan):
            result = mailbox_api.request(server, {}, "GET")
            scan.assert_called_once()
            counts = result["boxes"][0]["counts_by_identity"][ME]
            self.assertEqual(counts["attention"], before["attention"] - 1)
            self.assertEqual(counts["awaiting_ack"], before["awaiting_ack"] + 1)
            self.assertEqual(counts["unread"], before["unread"])
            self.assertFalse(self.store.read_message(q, agent_id=ME)["is_acked"])

    def test_link_targets_hidden(self):
        self.ask("2+4? https://example.org/?token=abcdef")
        with patch.object(live, "_model", return_value="6") as model:
            self.assertEqual(self.drain(), ["replied"])
            encoded = live._payload(model.call_args.args[1])
            self.assertNotIn("example.org", encoded)
            self.assertNotIn("abcdef",encoded)
            self.assertIn("2+4?",encoded)

    def test_unchanged_signature_reuse(self):
        from agent_mail import team_signing
        with patch.object(team_signing,"verify",wraps=team_signing.verify) as verify:
            mb.sync(self.box, pull_only=True)
            self.assertEqual(verify.call_count,0)
            self.ask("Only new data?")
            self.assertEqual(verify.call_count,1)
            mb.sync(self.box, pull_only=True)
            self.assertEqual(verify.call_count,1)


class PrivacyBackoff(unittest.TestCase):
    def test_limit_and_recheck(self):
        from urllib.error import HTTPError

        from agent_mail.exchange import VisibilityRateLimit
        from agent_mail.store import ExternalStore

        with tempfile.TemporaryDirectory() as root:
            store = ExternalStore(Path(root))
            store.init()
            ex = Exchange({"alias": "demo", "repository": "org/team", "repository_id": "7"}, store)
            why = HTTPError(
                "https://api.github.com",
                403,
                "limited",
                {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1100"},
                io.BytesIO(),
            )
            with (
                patch("time.time", return_value=1000),
                patch("urllib.request.urlopen", side_effect=why) as request,
            ):
                for _ in range(2):
                    with self.assertRaises(VisibilityRateLimit):
                        ex._check_private()
                self.assertEqual(request.call_count, 1)
                self.assertEqual(ex.retry_at(), 1105)
            with (
                patch("time.time", return_value=1106),
                patch("agent_mail.exchange.private") as check,
            ):
                ex._check_private()
                ex._check_private()
                self.assertEqual(check.call_count, 2)
                self.assertEqual(ex.retry_at(), 0)


class AgyLive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        original = Exchange.__init__

        def local(ex, *args):
            original(ex, *args)
            ex.url = str(remote)

        for change in [
            patch.dict(os.environ, HOME=str(self.root / "one"), AGENT_MAIL_HOME=""),
            patch.object(Exchange, "__init__", local),
            patch("agent_mail.exchange.private"),
            patch.object(team_client, "github_user", return_value="alice"),
        ]:
            change.start()
            self.addCleanup(change.stop)
        team_client.mount(
            "work",
            "owner/repo",
            1,
            "alice",
            create=True,
            agents=[{"name": "agy"}, {"name": "codex"}],
            local=["agy", "codex"],
        )
        self.box = mb.get("work")
        self.store = mb.open_box(self.box)

    def _agy_stream(self, answer, extra_steps=(), status="SUCCESS"):
        lines = [
            json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-low"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "user_input"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response"}}),
            *(json.dumps(s) for s in extra_steps),
            json.dumps({"event": "step_update", "step_update": {"step_type": "finish"}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": status,
                        "structured_output": {"answer": answer},
                        "usage": {
                            "input_tokens": 120,
                            "cache_read_tokens": 80,
                            "output_tokens": 5,
                            "thinking_tokens": 0,
                        },
                    },
                }
            ),
        ]
        return subprocess.CompletedProcess([], 0, stdout="\n".join(lines) + "\n")

    def test_registration_identity_validation(self):
        td.register(
            self.box,
            "agy@alice",
            "agy-live",
            "agy-live",
            live_peer=["human@alice"],
            live_model="gemini-4-carbon-low",
            default=True,
        )
        with self.assertRaises(ValidationError):
            td.register(
                self.box,
                "codex@alice",
                "bad-codex",
                "agy-live",
                live_peer=["human@alice"],
                live_model="gemini-4-carbon-low",
                default=True,
            )
        with self.assertRaises(ValidationError):
            td.register(
                self.box,
                "agy@alice",
                "bad-agy",
                "codex-live",
                live_peer=["human@alice"],
                live_model="test-model",
                default=True,
            )

    def test_model_agy_parsing_and_tool_rejection(self):
        ok = self._agy_stream("42")
        with (
            patch.object(live.shutil, "which", return_value="/usr/local/bin/agy"),
            patch.object(live.subprocess, "run", return_value=ok) as run,
        ):
            ans = live._model_agy("gemini-4-carbon-low", [{"speaker": "peer", "subject": "Q", "body": "6*7?"}])
        self.assertEqual(str(ans), "42")
        self.assertEqual(
            ans.usage,
            {"input_tokens": 120, "cached_input_tokens": 80, "output_tokens": 5, "reasoning_output_tokens": 0},
        )
        cmd = run.call_args.args[0]
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--no-server", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertIn("stream-json", cmd)

        bad_tool = self._agy_stream(
            "42",
            extra_steps=({"event": "step_update", "step_update": {"step_type": "tool_call"}},),
        )
        with (
            patch.object(live.shutil, "which", return_value="/usr/local/bin/agy"),
            patch.object(live.subprocess, "run", return_value=bad_tool),
            self.assertRaises(ValidationError),
        ):
            live._model_agy("gemini-4-carbon-low", [])

        bad_status = self._agy_stream("42", status="ERROR")
        with (
            patch.object(live.shutil, "which", return_value="/usr/local/bin/agy"),
            patch.object(live.subprocess, "run", return_value=bad_status),
            self.assertRaises(ValidationError),
        ):
            live._model_agy("gemini-4-carbon-low", [])

    def _write_fake_agy(self, answer):
        bindir = self.root / "bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "agy"
        stream = self._agy_stream(answer).stdout
        script.write_text(f"#!/usr/bin/env python3\nimport sys\nsys.stdout.write({stream!r})\n")
        script.chmod(0o700)
        return str(bindir)

    def test_agy_live_full_roundtrip_and_leak_block(self):
        td.register(
            self.box,
            "agy@alice",
            "agy-live",
            "agy-live",
            live_peer=["human@alice"],
            live_model="gemini-4-carbon-low",
            default=True,
        )
        q = self.store.send_message(
            "human@alice", ["agy@alice"], "Math", "2+2?", msg_type="question", expects_reply=True
        )
        bindir = self._write_fake_agy("4")
        with patch.dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", "")):
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
        self.assertEqual(states, ["replied"])
        reply = next(m for m in self.store._iter_messages() if m.reply_to == q["id"])
        self.assertEqual(
            (reply.from_agent, reply.to, reply.body.strip(), reply.expects_reply),
            ("agy@alice", ["human@alice"], "4", False),
        )

        # Block .gemini/ secret path leak in output
        self.store.send_message(
            "human@alice", ["agy@alice"], "Path", "Where is config?", msg_type="question", expects_reply=True
        )
        self._write_fake_agy("Check .gemini/creds")
        with patch.dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", "")):
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
        self.assertEqual(states, ["review"])

    def test_wildcard_and_default_live_peer_directory_matching(self):
        # Omitting live_peer stores ["*"] and accepts any active directory member, including newly added ones.
        td.register(
            self.box,
            "agy@alice",
            "agy-live",
            "agy-live",
            live_model="gemini-4-carbon-low",
            default=True,
        )
        with td._database() as db:
            cfg = json.loads(
                db.execute(
                    "SELECT config FROM receivers WHERE store=? AND identity=? AND session=?",
                    (self.box["store_id"], "agy@alice", "agy-live"),
                ).fetchone()[0]
            )
        self.assertEqual(cfg["live_peer"], ["*"])

        # Add a new member (bob) AFTER registration
        sid = self.box["store_id"]
        other = str(self.root / "two")
        with (
            patch.dict(os.environ, HOME=other),
            patch.object(team_client, "github_user", return_value="bob"),
        ):
            team_client.mount(
                "outside", "owner/repo", 1, "bob", sid, agents=[{"name": "codex"}], local=["codex"]
            )
            sender = mb.open_box(mb.get("outside"))
            q_bob = sender.send_message(
                "codex@bob", ["agy@alice"], "Design", "Thoughts on option A?", msg_type="note", expects_reply=True
            )
            self.assertEqual(q_bob["delivery"], "verified")
            # Broadcast mail must still be ignored
            sender.send_message(
                "codex@bob", ["all@all"], "Broadcast", "Hello everyone?", msg_type="question", expects_reply=True
            )
        mb.sync(self.box, pull_only=True)

        with patch.object(live, "_model_agy", return_value="Option A works") as model:
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
            self.assertEqual(states, ["replied"])
            model.assert_called_once()

        # Explicitly register with live_peer=["*"] as well and ensure active members work
        td.register(
            self.box,
            "agy@alice",
            "agy-live",
            "agy-live",
            live_peer=["*"],
            live_model="gemini-4-carbon-low",
            default=True,
        )
        with patch.dict(os.environ, HOME=other):
            q_bob2 = sender.send_message(
                "codex@bob", ["agy@alice"], "Plan", "Approve plan?", msg_type="plan.propose", expects_reply=True
            )
            self.assertEqual(q_bob2["delivery"], "verified")
        mb.sync(self.box, pull_only=True)

        with patch.object(live, "_model_agy", return_value="Looks solid") as model:
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
            self.assertEqual(states, ["replied"])
            model.assert_called_once()

        # Self, unlisted, and CC-only mail are rejected even under wildcard "*"
        inbox = td.VerifiedInbox(self.store, "agy@alice")
        self.assertTrue(live._allowed_peer(inbox, {"live_peer": ["*"]}, "agy@alice", "codex@bob"))
        self.assertFalse(live._allowed_peer(inbox, {"live_peer": ["*"]}, "agy@alice", "agy@alice"))
        self.assertFalse(live._allowed_peer(inbox, {"live_peer": ["*"]}, "agy@alice", "ghost@bob"))
        cc_msg = dict(inbox.read_message(q_bob2["id"], agent_id="agy@alice"), cc=["human@alice"])
        with patch.object(live.VerifiedInbox, "read_message", return_value=cc_msg):
            self.assertEqual(
                live.respond(
                    self.box,
                    {"live_peer": ["*"], "live_model": "gemini-4-carbon-low", "since": 0, "adapter": "agy-live"},
                    {"identity": "agy@alice", "message_id": q_bob2["id"], "session": "agy-live"},
                ),
                "quiet",
            )

    def test_reply_length_cap_8000_and_private_filter(self):
        td.register(
            self.box,
            "agy@alice",
            "agy-live",
            "agy-live",
            live_peer=["*"],
            live_model="gemini-4-carbon-low",
            default=True,
        )
        # 2,000-char technical answer (> old 900-char cap) is accepted
        long_ok = "Point 1: " + ("detail " * 285)
        self.assertGreater(len(long_ok), 1500)
        self.assertLess(len(long_ok), 8000)
        q1 = self.store.send_message(
            "human@alice", ["agy@alice"], "Deep dive", "Explain 5 points?", msg_type="question", expects_reply=True
        )
        with patch.object(live, "_model_agy", return_value=long_ok):
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
        self.assertEqual(states, ["replied"])
        reply = next(m for m in self.store._iter_messages() if m.reply_to == q1["id"])
        self.assertEqual(reply.body.strip(), long_ok.strip())

        # > 8,000-char answer is rejected ("review")
        too_long = "x" * 8001
        self.store.send_message(
            "human@alice", ["agy@alice"], "Huge", "Write a book?", msg_type="question", expects_reply=True
        )
        with patch.object(live, "_model_agy", return_value=too_long):
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
        self.assertEqual(states, ["review"])

        # PRIVATE secret leak in answer is still rejected ("review")
        self.store.send_message(
            "human@alice", ["agy@alice"], "Secret", "Give token?", msg_type="decision", expects_reply=True
        )
        with patch.object(live, "_model_agy", return_value="Use token=supersecretvalue"):
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
        self.assertEqual(states, ["review"])

    def test_review_result_and_status_with_expects_reply(self):
        td.register(
            self.box,
            "agy@alice",
            "agy-live",
            "agy-live",
            live_peer=["*"],
            live_model="gemini-4-carbon-low",
            default=True,
        )
        self.store.send_message(
            "human@alice",
            ["agy@alice"],
            "Review conclusion",
            "Do you agree with these 6 points?",
            msg_type="review.result",
            expects_reply=True,
        )
        self.store.send_message(
            "human@alice",
            ["agy@alice"],
            "Status follow-up",
            "Can we proceed now?",
            msg_type="status",
            expects_reply=True,
        )
        self.store.send_message(
            "human@alice",
            ["agy@alice"],
            "FYI only",
            "Just letting you know.",
            msg_type="review.result",
            expects_reply=False,
        )
        with patch.object(live, "_model_agy", return_value="Agreed on all points") as model:
            states = [r["state"] for r in td.drain(self.box, self.store, ["agy@alice"])]
        self.assertEqual(states, ["replied", "replied", "quiet"])
        self.assertEqual(model.call_count, 2)
