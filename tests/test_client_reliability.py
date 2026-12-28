"""Local bare Git, disposable keys and mailbox roots. No external service or model."""

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent_mail import ai_mail, cli, desktop, mailboxes as mb
from agent_mail import team_client as client, team_delivery as delivery
from agent_mail.exchange import Exchange
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.store import MailStore, ValidationError
from agent_mail.sync import init_git_sync, sync_store
from tests import test_team_live as fixtures
from tests.test_codex_router import ALPHA, BRAVO, CONFIG, HUB


class TeamReliability(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.Live()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.box, self.store, self.ask = fixture.box, fixture.store, fixture.ask
        self.box["autosync"] = True
        self.identity = "helper@alice"
        delivery.register(self.box, self.identity, "desk", "session", default=True)
        self.tmp = self.store.tmp_dir

    def state(self, mid):
        with delivery._database() as db:
            row = db.execute("SELECT state,reason FROM deliveries WHERE message_id=?", (mid,)).fetchone()
            return tuple(row) if row else None

    def test_interrupted_queue_write_reconciles_original_id(self):
        write = self.store._atomic_write_json

        def cut(path, data):
            if path.name == "outbox.json":
                raise SystemExit("simulated process exit")
            write(path, data)

        with patch.object(type(self.store), "_atomic_write_json", side_effect=cut):
            with self.assertRaises(SystemExit):
                self.ask("Staged once", to=self.identity)
        mid, = [m.id for m in self.store._iter_messages() if m.to == [self.identity]]
        self.assertEqual(client.refresh("work")["published"], 1)
        self.assertEqual(client.refresh("work")["published"], 0)
        self.assertEqual(self.state(mid), ("offered", "default"))
        ex = Exchange(self.box, self.store)
        self.assertEqual(sum(mid in p for p in ex.inspect(ex.head())), 1)

    def test_lost_push_receipt_does_not_push_twice(self):
        commit = Exchange.commit

        def lose_receipt(ex, *args):
            commit(ex, *args)
            raise ValidationError("lost confirmation")

        with patch.object(Exchange, "commit", lose_receipt):
            sent = self.store.send_message(fixtures.PEER, [self.identity], "Subject", "Body")
        self.assertEqual(sent["delivery"], "pending")
        mid = sent["id"]
        self.assertIn(mid, json.loads((self.tmp / "outbox.json").read_text()))
        with patch.object(Exchange, "commit") as push:
            result = client.refresh("work")
            self.assertEqual((result["published"], result["pending"]), (0, 0))
            self.assertEqual(self.state(mid)[0], "offered")
            push.assert_not_called()
        self.assertIn(mid, delivery.VerifiedInbox(self.store, self.identity).messages)

    def test_interrupted_intent_requires_exact_bytes_and_binding(self):
        with patch.object(mb, "recover_intent", side_effect=[None, SystemExit]):
            with self.assertRaises(SystemExit):
                self.ask("Original", to=self.identity)
        intent = self.tmp / "send-intent.json"
        record = json.loads(intent.read_text())
        path = self.store.messages_dir / record["name"]
        original = path.read_bytes()
        self.store._atomic_write_json(intent, dict(record, store_id="wrong"))
        with self.assertRaises(ValidationError):
            mb.sync(self.box)
        self.store._atomic_write_json(intent, record)
        path.write_bytes(original + b"tampered")
        with self.assertRaises(ValidationError):
            mb.sync(self.box)
        path.write_bytes(original)
        self.assertEqual(mb.sync(self.box)["published"], 1)

    def test_check_team_only_exposes_verified_recipients(self):
        mid = self.ask("Signed", to=self.identity)
        _, path = self.store._resolve_message(mid)
        path.with_name(mid + "_aaa.md").write_text(path.read_text().replace("Signed", "Untrusted"))
        with patch.object(Exchange, "git", side_effect=AssertionError("Offline check")):
            row = ai_mail.check(self.store, self.identity, mid)
        self.assertEqual((row["store_id"], row["state"]), (self.box["store_id"], "read-only"))
        self.assertEqual(row["body"].strip(), "Signed")
        self.assertFalse(row["read"] or row["ack"])
        with self.assertRaises(ValidationError):
            ai_mail.check(self.store, fixtures.ME, mid)
        with self.assertRaises(ValidationError):
            ai_mail.answer(self.store, self.identity, mid, "Reply")

    def test_team_brief_only_returns_verified_incoming_answer(self):
        parent = self.ask("Private question", author=self.identity, to=fixtures.PEER)
        mid = self.ask("Signed answer", to=self.identity, parent=parent, kind="note", expects=False)
        with patch.object(Exchange, "git", side_effect=AssertionError("Offline check")):
            brief = ai_mail.check(self.store, self.identity, mid, brief=True)
        self.assertEqual(brief["body"].strip(), "Signed answer")
        self.assertEqual(brief["reply_to"], parent)
        self.assertNotIn("original", brief)
        self.assertNotIn("subject", brief)
        self.assertNotIn("Private question", str(brief))
        with self.assertRaises(ValidationError):
            ai_mail.check(self.store, fixtures.ME, mid, brief=True)
        snapshot = delivery.VerifiedInbox(self.store, self.identity)
        _, path = self.store._resolve_message(mid)
        path.write_bytes(path.read_bytes() + b"tampered")
        with patch.object(delivery, "VerifiedInbox", return_value=snapshot), self.assertRaises(ValidationError):
            ai_mail.check(self.store, self.identity, mid, brief=True)
        with self.assertRaises(ValidationError):
            ai_mail.check(self.store, self.identity, mid, brief=True)

    def test_check_pending_reply_does_not_report_verified(self):
        mid = self.ask("Question", to=self.identity)
        unrelated = self.ask("Other question", to=self.identity)
        with patch.object(Exchange, "commit", side_effect=ValidationError("offline")):
            reply = self.store.send_message(self.identity, None, "", "Answer", reply_to=mid)
        self.assertEqual(ai_mail.check(self.store, self.identity, mid)["replies"], {reply["id"]: "pending"})
        self.assertEqual(ai_mail.check(self.store, self.identity, reply["id"])["delivery"], "pending")
        _, path = self.store._resolve_message(reply["id"])
        duplicate = path.with_name(reply["id"] + "_zzz.md")
        duplicate.write_text(path.read_text().replace(mid, unrelated))
        with self.assertRaises(ValidationError):
            ai_mail.check(self.store, self.identity, unrelated)
        duplicate.unlink()
        mb.sync(self.box)
        self.assertEqual(ai_mail.check(self.store, self.identity, mid)["replies"], {reply["id"]: "verified"})

    def test_remote_failure_on_due_poll_still_routes_local_mail(self):
        mid = self.ask("Already here", to=self.identity)
        with patch.object(Exchange, "git", side_effect=OSError("offline")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(client.run(once=True, live=["work"]), 1)
        self.assertEqual(self.state(mid), ("offered", "default"))
        self.assertFalse((self.tmp / "last-sync.json").exists())

    def test_interrupted_delivery_does_not_pin_the_thread(self):
        mid = self.ask("First", to=self.identity)
        with patch.object(delivery, "_dispatch", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                client.refresh("work")
        self.assertEqual(self.state(mid)[0], "reserved")
        follow = self.ask("Follow-up", to=self.identity, parent=mid)
        with patch.object(delivery, "_dispatch", return_value="offered") as adapter:
            client.refresh("work")
            client.refresh("work")
        self.assertEqual(self.state(mid), ("review", "adapter-interrupted"))
        self.assertEqual(self.state(follow)[0], "offered")
        self.assertEqual([c.args[2]["message_id"] for c in adapter.call_args_list], [follow])

    def test_slow_adapter_does_not_hold_next_fetch(self):
        mid = self.ask("Slow", to=self.identity)
        started, released, fetched = threading.Event(), threading.Event(), threading.Event()
        other, timed_out = [], []

        def slow(box, cfg, event, is_broadcast):
            self.assertFalse(is_broadcast)
            if event["message_id"] == mid:
                started.set()
                if not released.wait(3):
                    timed_out.append(event["message_id"])
            return "offered"

        def poll(ex, *args, **kwargs):
            if args[0] == "ls-remote" and other and not released.is_set():
                fetched.set()
            return original_git(ex, *args, **kwargs)

        def wait(*args, **kwargs):
            if not other:
                self.assertTrue(started.wait(2))
                other.append(self.ask("Later", to=self.identity))
                (self.tmp / "last-sync.json").unlink()
                return
            self.assertFalse(timed_out)
            self.assertTrue(fetched.is_set())
            released.set()
            raise StopIteration

        original_git = Exchange.git
        with patch.object(delivery, "_dispatch", side_effect=slow) as adapter, \
                patch.object(Exchange, "git", poll), patch.object(client, "_wait_live", wait), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                with self.assertRaises(StopIteration):
                    client.run(live=["work"])
            finally:
                released.set()
            client.refresh("work")
        self.assertCountEqual([c.args[2]["message_id"] for c in adapter.call_args_list], [mid, *other])
        self.assertEqual(self.state(other[0])[0], "offered")


class DirectWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.store = MailStore(self.home)
        self.store.init()
        env = patch.dict(os.environ, CODEX_THREAD_ID=ALPHA, AGENT_MAIL_AGENT="codex")
        env.start()
        self.addCleanup(env.stop)

    def question(self, **kwargs):
        return self.store.send_message("agy", "codex", "Alpha", "Question", msg_type="question", **kwargs)["id"]

    def test_repeated_concurrent_answers_keep_one_original_id(self):
        mid = self.question(target_session=ALPHA)
        with ThreadPoolExecutor(6) as pool:
            answers = list(pool.map(lambda n: ai_mail.answer(self.store, "codex", mid, str(n)), range(6)))
        self.assertEqual(len({m["id"] for m in answers}), 1)
        self.assertEqual(sum(m.get("state") == "existing" for m in answers), 5)
        reply = self.store.read_message(answers[0]["id"])
        self.assertEqual((reply["reply_to"], reply["to"], reply["thread_id"]), (mid, ["agy"], mid))
        self.assertEqual(self.store.get_thread(mid)["count"], 2)
        self.assertFalse(list(self.store.cursors_dir.glob("*.json")))

    def test_remote_reply_from_another_device_is_reused_before_sending(self):
        from agent_mail.outgoing import git

        remote = self.home / "remote.git"
        remote.mkdir()
        git(remote, "init", "--bare", "-b", "main")
        writer = self.home / "writer"
        reader = self.home / "reader"
        init_git_sync(writer, str(remote))
        other = MailStore(writer)
        question = other.send_message("agy", "codex", "Question", "How many?", msg_type="question")
        sync_store(writer)
        init_git_sync(reader, str(remote))
        old = other.send_message("codex", None, "", "Six", reply_to=question["id"])
        sync_store(writer)
        before = git(remote, "rev-parse", "main")
        result = ai_mail.answer(MailStore(reader), "codex", question["id"], "Seven")
        self.assertEqual((result["state"], result["id"]), ("existing", old["id"]))
        self.assertEqual(git(remote, "rev-parse", "main"), before)
        self.assertEqual(len(list((reader / "messages").glob("*.md"))), 1)

    def test_read_only_scope_and_explicit_delegation(self):
        core = desktop.Desktop(self.store, "codex")
        core.seed(CONFIG)
        mid = self.question(target_session=HUB)
        msg = self.store.read_message(mid, agent_id="codex")
        self.assertTrue(core.reserve(msg, core.route(msg)))
        core.finish(mid, "delivered")
        self.assertEqual(ai_mail.check(self.store, "codex", mid)["state"], "open")
        for sid in (BRAVO, HUB):
            with patch.dict(os.environ, CODEX_THREAD_ID=sid):
                self.assertEqual(ai_mail.check(self.store, "codex", mid)["state"], "wrong-session")
                with self.assertRaises(ValidationError):
                    ai_mail.answer(self.store, "codex", mid, "Out of scope")
        core.unregister(ALPHA)
        self.assertEqual(ai_mail.check(self.store, "codex", mid)["state"], "wrong-session")
        self.assertEqual(self.store.get_thread(mid)["count"], 1)

    def test_router_and_reply_only_are_read_only(self):
        core = desktop.Desktop(self.store, "codex")
        core.seed(CONFIG)
        sid = "reply-only"
        core.register(sid, self.home, replies_only=True)
        for caller in (HUB, sid):
            with patch.dict(os.environ, CODEX_THREAD_ID=caller):
                mid = self.question(target_session=caller)
                self.assertEqual(ai_mail.check(self.store, "codex", mid)["state"], "read-only")
                with self.assertRaises(ValidationError):
                    ai_mail.answer(self.store, "codex", mid, "Blocked")
        sent = self.store.send_message("codex", "agy", "Review", "How many?", expects_reply=True)
        core.bind(sent["id"], sid, "agy", question=sent["id"])
        reply = self.store.send_message("agy", None, "", "Six", reply_to=sent["id"])
        msg = self.store.read_message(reply["id"], agent_id="codex")
        self.assertTrue(core.reserve(msg, core.route(msg)))
        core.finish(msg["id"], "delivered")
        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            row = ai_mail.check(self.store, "codex", msg["id"])
            self.assertEqual((row["state"], row["body"].strip()), ("notice", "Six"))
            with self.assertRaises(ValidationError):
                ai_mail.answer(self.store, "codex", msg["id"], "Blocked")

    def brief_pair(self, question="How many?", answer="Six"):
        core = desktop.Desktop(self.store, "codex")
        core.seed(CONFIG)
        sent = self.store.send_message("codex", "agy", "Review", question, expects_reply=True)
        core.bind(sent["id"], ALPHA, "agy", question=sent["id"])
        reply = self.store.send_message("agy", None, "", answer, reply_to=sent["id"])
        msg = self.store.read_message(reply["id"], agent_id="codex")
        self.assertTrue(core.reserve(msg, core.route(msg)))
        return core, sent["id"], msg["id"]

    def test_cli_brief_reads_pair_only_in_original_session(self):
        core, parent, mid = self.brief_pair()
        before = ai_mail.check(self.store, "codex", mid)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["check", mid, "--home", str(self.home),
                                       "--as", "codex", "--brief"]), 0)
        row = json.loads(out.getvalue())
        self.assertEqual((row["id"], row["reply_to"], row["state"]), (mid, parent, "notice"))
        self.assertEqual((row["original"], row["body"].strip()), ("Review\nHow many?", "Six"))
        self.assertEqual((row["from"], row["to"]), ("agy", ["codex"]))
        self.assertNotIn("subject", row)
        self.assertEqual(ai_mail.check(self.store, "codex", mid), before)
        self.assertNotIn("body", ai_mail.check(self.store, "codex", parent))
        self.assertFalse(list(self.store.cursors_dir.glob("*.json")))
        core.finish(mid, "delivered")
        self.assertEqual(ai_mail.check(self.store, "codex", mid, brief=True), row)
        with patch.dict(os.environ, CODEX_THREAD_ID=BRAVO), patch(
            "agent_mail.review_sessions.can_preview", return_value=True
        ):
            self.assertEqual(ai_mail.check(self.store, "codex", mid, brief=True),
                             {"id": mid, "state": "wrong-session"})
        core.unbind(parent)
        self.assertNotIn("original", ai_mail.check(self.store, "codex", mid, brief=True))

    def test_brief_in_active_origin_during_busy_retry(self):
        core, _, mid = self.brief_pair("    snippet()")
        core.finish(mid, "busy")
        self.assertEqual(ai_mail.check(self.store, "codex", mid, brief=True)["original"],
                         "Review\n    snippet()")
        self.assertEqual(core.delivery(mid)["state"], "busy")
        with patch.dict(os.environ, CODEX_THREAD_ID=BRAVO):
            self.assertNotIn("body", ai_mail.check(self.store, "codex", mid, brief=True))

    def test_brief_omits_an_unavailable_or_mismatched_parent(self):
        _, parent, mid = self.brief_pair()
        item, path = self.store._resolve_message(parent)

        def check_missing():
            row = ai_mail.check(self.store, "codex", mid, brief=True)
            self.assertTrue(row["original_unavailable"])
            self.assertNotIn("original", row)
            self.assertEqual(row["body"].strip(), "Six")

        duplicate = path.with_name(parent + "_duplicate.md")
        duplicate.write_bytes(path.read_bytes())
        check_missing()
        duplicate.unlink()
        for change in ({"to": ["cc"]}, {"cc": ["cc"]}, {"from": "cc"}, {"id": mid},
                       {"thread_id": mid}, {"expects_reply": False}):
            with self.subTest(change=change):
                path.write_text(dump_frontmatter(dict(item.to_frontmatter(), **change), "Other"))
                check_missing()
        path.write_bytes(b"\xff")
        check_missing()
        path.unlink()
        check_missing()

    def test_brief_only_bounds_original_and_omits_it_after_archive(self):
        _, _, mid = self.brief_pair("问" * 1601, "答" * 1900)
        row = ai_mail.check(self.store, "codex", mid, brief=True)
        self.assertEqual(row["original"], "Review\n" + "问" * 1593)
        self.assertTrue(row["original_truncated"])
        self.assertEqual(row["body"].strip(), "答" * 1900)
        self.store.mark_messages("codex", mid, archive=True)
        archived = ai_mail.check(self.store, "codex", mid, brief=True)
        self.assertTrue(archived["archived"])
        self.assertNotIn("original", archived)

    def test_brief_accepts_a_subject_only_question(self):
        _, _, mid = self.brief_pair("")
        self.assertEqual(ai_mail.check(self.store, "codex", mid, brief=True)["original"], "Review")

    def test_brief_does_not_follow_another_parent_in_the_same_thread(self):
        core, parent, mid = self.brief_pair()
        other = self.store.send_message("codex", "agy", "Another", "Separate",
                                        thread_id=parent, expects_reply=True)
        core.bind(parent, ALPHA, "agy", question=other["id"])
        item, path = self.store._resolve_message(mid)
        path.write_text(dump_frontmatter(dict(item.to_frontmatter(), reply_to=other["id"]), "Six"))
        self.assertEqual(ai_mail.check(self.store, "codex", mid, brief=True),
                         {"id": mid, "state": "wrong-session"})

    def test_reject_prefix_cc_wrong_target_and_acknowledged_mail(self):
        mid = self.question()
        with self.assertRaises(ValidationError):
            ai_mail.check(self.store, "codex", mid[:12])
        with self.assertRaises(ValidationError):
            ai_mail.answer(self.store, "codex", self.question(cc=["cc"]), "No CC")
        with self.assertRaises(ValidationError):
            ai_mail.answer(self.store, "codex", self.question(target_session=BRAVO), "No")
        self.store.mark_messages("codex", mid, ack=True, force=True)
        self.assertEqual(ai_mail.check(self.store, "codex", mid)["state"], "closed")
        with self.assertRaises(ValidationError):
            ai_mail.answer(self.store, "codex", mid, "No")

    def test_ack_error_and_confirmed_send_return_id_without_echo(self):
        mid = self.question()
        out = io.StringIO()
        with patch.object(MailStore, "mark_messages", side_effect=OSError("private")), \
                contextlib.redirect_stdout(out):
            status = cli.main(["reply", mid, "--from", "codex", "--body", "answer",
                               "--ack", "--json", "--home", str(self.home)])
        self.assertEqual(status, 3)
        result = json.loads(out.getvalue())
        self.assertEqual(result["ack_error"], "OSError")
        self.assertEqual(self.store.read_message(result["id"])["reply_to"], mid)
        self.assertNotIn("private", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = cli.main(["send", "--to", "agy", "--subject", "Review",
                               "--body", "no echo", "--confirm", "--home", str(self.home)])
        self.assertEqual(status, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["delivery"], "local")
        self.assertEqual(self.store.read_message(result["id"])["from"], "codex")
        self.assertNotIn("no echo", out.getvalue())
