"""Broadcast aliases, signed recipients and reply obligations. Local bare Git only."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_mail import cli, team, team_client, team_delivery
from agent_mail import mailboxes as mb
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.ids import generate_id
from agent_mail.mcp_server import AgentMailMCPServer
from agent_mail.models import Message, utc_now_iso
from agent_mail.store import MailStore, ValidationError
from agent_mail.watch import MailWatcher, default_watch_config
from agent_mail.web import AgentMailWebAPI
from tests import test_team_live as fixtures


class InternalBroadcast(unittest.TestCase):
    def test_alias_in_to_and_cc(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MailStore(Path(tmp) / "internal")
            store.init()
            direct = store.send_message("codex", "@all", "News", "Hello @all")
            copy = store.send_message("codex", "cc", "Copy", "Hello", cc=["@all"])
            self.assertEqual(store.read_message(direct["id"])["to"], ["all"])
            self.assertEqual(store.read_message(copy["id"])["cc"], ["all"])
            self.assertEqual(direct["body"], "Hello @all")
            self.assertEqual(
                {m["id"] for m in store.list_inbox("agy", unread_only=True)},
                {direct["id"], copy["id"]},
            )
            self.assertFalse(store.list_inbox("codex"))

    def test_legacy_alias_is_neither_replayed_nor_expanded_on_implicit_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MailStore(tmp)
            store.init()
            api = AgentMailWebAPI(store, default_agent="agy")
            watcher = MailWatcher(home=tmp, config=default_watch_config(agents=["cc"]))

            def legacy(sender, target):
                # Recreate the stored format from before alias support without
                # running the old fields through today's send-time normalizer.
                mid = generate_id()
                msg = Message(
                    id=mid, type="question", from_agent=sender, to=[target],
                    subject="Old question", body="Earlier", created_at=utc_now_iso(),
                    node="offline", thread_id=mid, expects_reply=True,
                )
                path = store.messages_dir / (mid + "_offline_question.md")
                path.write_text(dump_frontmatter(msg.to_frontmatter(), msg.body))
                return mid

            old = legacy("codex", "@all")
            self.assertEqual(store.read_message(old)["to"], ["@all"])
            reply = api.create_message({"reply_to": old, "body": "Private"})["message"]
            self.assertEqual(reply["to"], ["codex"])
            for fields in ({"to": "@all"}, {"to": "codex", "cc": ["@all"]}):
                with self.assertRaises(ValidationError):
                    store.send_message("agy", subject="", body="Private", reply_to=old, **fields)
            # A historical sender may also have used the literal alias as its name.
            direct = legacy("@all", "agy")
            with self.assertRaises(ValidationError):
                api.create_message({"reply_to": direct, "body": "Private", "expects_reply": True})
            with self.assertRaises(ValidationError):
                store.send_message("agy", None, "", "Private", reply_to=direct)
            self.assertFalse(store.list_inbox("cc"))
            control = store.send_message("codex", "cc", "Current", "Hello", expects_reply=True)
            candidates = watcher._collect_candidates(dry_run=True)
            self.assertEqual([c.msg["id"] for c in candidates], [control["id"]])


class TeamBroadcast(unittest.TestCase):
    def setUp(self):
        self.live = fixtures.Live()
        self.addCleanup(self.live.doCleanups)
        self.live.setUp()
        self.store = self.live.store
        dispatch = patch.object(team_delivery, "_dispatch", return_value="offered")
        self.dispatch = dispatch.start()
        self.addCleanup(dispatch.stop)

    def inbox(self, identity, **kwargs):
        return {m["id"] for m in self.store.list_inbox(identity, limit=0, **kwargs)}

    def test_alias_signed_once_without_changing_existing_mail(self):
        old = self.live.ask("Earlier", to="all@all")
        _, path = self.store._resolve_message(old)
        original = path.read_bytes()
        mid = self.live.ask("Hello @all", to="@all")
        mb.sync(self.live.box, pull_only=True)
        for identity in ("codex@alice", "helper@alice"):
            view = team_delivery.VerifiedInbox(self.store, identity)
            self.assertEqual(view.read_message(mid)["to"], ["all@all"])
            self.assertIn(old, view.messages)
        self.assertEqual(path.read_bytes(), original)
        self.assertNotIn(mid, self.inbox("human@alice"))
        self.assertEqual(self.live.drain(), ["offered", "offered"])
        self.assertEqual([c.args[2]["message_id"] for c in self.dispatch.call_args_list], [old, mid])
        self.assertFalse(self.live.drain())
        self.assertEqual(self.dispatch.call_count, 2)
        for args in (
            {"to": ["@all", "codex@alice"]},
            {"to": "@all", "cc": ["helper@alice"]},
            {"to": "@all", "target_session": "desk"},
        ):
            with self.assertRaises(ValidationError):
                self.store.send_message("human@alice", subject="Invalid", body="No", **args)
        other = mb.open_box(mb.bind("personal", "owner/personal", 2, "human", ["bob"]))
        with self.assertRaises(ValidationError):
            other.send_message("human", "@all", "Invalid", "No")

    def test_signed_audiences_across_two_accounts(self):
        owner, agent, helper = "human@alice", "codex@alice", "helper@alice"
        targets = {
            "all@all": {owner, agent, helper},
            "human@all": {owner},
            "agents@all": {agent, helper},
            "all@alice": {owner, agent, helper},
            "all@bob": set(),
            "#design": {agent},
        }
        team_delivery.register(self.live.box, helper, "desk", "session", default=True)
        sent = {}
        with patch.dict(os.environ, HOME=str(self.live.root / "two")), patch.object(
            team_client, "github_user", return_value="bob"
        ):
            team_client.mount("peer", "owner/repo", 1, "bob", self.live.box["store_id"])
            box = mb.get("peer")
            peer = mb.open_box(box)
            self.assertEqual(team.announce(box, team.group("design", [agent]))["delivery"], "verified")
            for target in targets:
                for expects in (False, True):
                    msg = peer.send_message(
                        "human@bob", target, "Question", "Ready?",
                        msg_type="question", expects_reply=expects,
                    )
                    self.assertEqual(msg["delivery"], "verified")
                    sent[msg["id"]] = (target, expects)
            # Later membership changes cannot change the signed recipient snapshot.
            self.assertEqual(team.announce(box, team.group("design", [helper]))["delivery"], "verified")
            self.assertFalse(peer.list_inbox("human@bob", unreplied_only=True, include_sent=True))

        expected = {(who, mid) for mid, (target, _) in sent.items()
                    for who in targets[target] if who != owner}
        self.assertEqual(team_client.refresh("work")["routes"], len(expected))
        self.assertEqual(team_client.refresh("work")["routes"], 0)
        self.assertCountEqual(
            [(c.args[2]["identity"], c.args[2]["message_id"]) for c in self.dispatch.call_args_list],
            expected,
        )
        for identity in (owner, agent, helper):
            with self.subTest(identity=identity):
                visible = {m for m, (t, _) in sent.items() if identity in targets[t]}
                required = {m for m in visible if sent[m][1]}
                self.assertEqual(self.inbox(identity, unread_only=True) & sent.keys(), visible)
                self.assertEqual(self.inbox(identity, unreplied_only=True), required)
                view = team_delivery.VerifiedInbox(self.store, identity)
                self.assertEqual(view.messages.keys() & sent.keys(), visible)
                for mid in sent:
                    self.assertEqual(
                        self.store.read_message(mid, agent_id=identity)["needs_reply"],
                        mid in required,
                    )
                result = AgentMailMCPServer(self.store, identity)._dispatch_request(
                    "tools/call", {"name": "mail_inbox", "arguments": {"unreplied_only": True}}
                )
                self.assertFalse(result["isError"])
                items = json.loads(result["content"][0]["text"])["data"]
                self.assertEqual({m["id"] for m in items}, required)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli.main([
                        "--mailbox", "work", "inbox", "--as", identity, "--unreplied", "--json"
                    ]), 0)
                self.assertEqual({m["id"] for m in json.loads(out.getvalue())}, required)

    def test_only_a_reply_by_that_recipient_unlocks_ack(self):
        agent, helper = "codex@alice", "helper@alice"
        mid = self.live.ask("Asked", to="agents@all", kind="note", expects=True)
        silent = self.live.ask("FYI", to="agents@all", expects=False)
        self.store.mark_messages(agent, [silent], ack=True)
        self.store.mark_messages(agent, [mid], read=True)
        self.assertEqual(self.inbox(agent, unreplied_only=True), {mid})
        with self.assertRaisesRegex(ValidationError, "Cannot ack"):
            self.store.mark_messages(agent, [mid], ack=True)
        with self.assertRaises(ValidationError):
            self.store.send_message(agent, "@all", "Re", "No", reply_to=mid)
        reply = self.store.send_message(agent, None, "", "Done", reply_to=mid)
        self.assertEqual(reply["delivery"], "verified")
        self.assertEqual(reply["to"], ["human@alice"])
        self.assertFalse(self.inbox(agent, unreplied_only=True))
        self.assertTrue(self.store.mark_messages(agent, [mid], ack=True)["ack"])
        self.assertEqual(self.inbox(helper, unreplied_only=True), {mid})
        with self.assertRaisesRegex(ValidationError, "Cannot ack"):
            self.store.mark_messages(helper, [mid], ack=True)
