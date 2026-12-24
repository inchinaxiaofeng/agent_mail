"""Disposable internal stores only. Never contact a Desktop or change real mail."""

import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_mail import cli
from agent_mail.desktop import Desktop, after_send
from agent_mail.store import MailStore, ValidationError
from tests.test_codex_router import CONFIG, HUB, ALPHA, BRAVO


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.store = MailStore(home=self.home)
        self.store.init()
        self.core = Desktop(self.store, "codex")
        self.core.seed(CONFIG)

    def mail(self, sender="agy", to="codex", subject="Alpha", **options):
        options.setdefault("msg_type", "question")
        return self.store.send_message(sender, to, subject, "body", **options)

    def command(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main([*args, "--home", str(self.home), "--json"])
        self.assertEqual(rc == 0, ok, out.getvalue() + err.getvalue())
        if ok:
            return json.loads(out.getvalue())

    def test_registry_isolated_and_revocation_survives_restart(self):
        self.core.unregister(ALPHA)
        core = Desktop(self.store, "codex")
        core.seed(CONFIG)
        self.assertNotIn(ALPHA, core.sessions())
        self.assertIsNone(core.route(self.mail(target_session=ALPHA)))
        agy = Desktop(self.store, "agy")
        agy.seed(CONFIG)
        self.assertIn(ALPHA, agy.sessions())
        m = self.mail("codex", "agy")
        choice = agy.route(m)
        self.assertEqual(choice["session_id"], ALPHA)
        self.assertTrue(agy.reserve(m, choice))
        self.assertIsNone(core.delivery(m["id"]))
        self.assertEqual(core.path.stat().st_mode & 0o777, 0o600)
        with patch.object(self.store, "mailbox", "external"):
            with self.assertRaises(ValidationError):
                Desktop(self.store, "codex")

    def test_only_one_reservation_across_consumers(self):
        m = self.mail()
        choice = self.core.route(m)
        with ThreadPoolExecutor(5) as pool:
            wins = list(pool.map(lambda _: Desktop(self.store, "codex").reserve(m, choice), range(5)))
        self.assertEqual(sum(wins), 1)
        self.assertTrue(self.core.finish(m["id"], "delivered"))
        self.core.bind(m["id"], BRAVO, "agy")
        self.assertIsNone(Desktop(self.store, "codex").route(m))
        self.assertEqual(self.core.route(self.mail(reply_to=m["id"]))["session_id"], BRAVO)
        other = self.mail("human", reply_to=m["id"])
        self.assertEqual(self.core.route(other)["reason"], "ownership-conflict")

    def test_quiet_and_uncertain(self):
        for options in [
            dict(cc=["cc"]),
            dict(to=["codex", "cc"]),
            dict(to="all"),
            dict(msg_type="status"),
            dict(msg_type="note"),
            dict(target_session="unknown"),
        ]:
            self.assertIsNone(self.core.route(self.mail(**options)))
        m = self.mail(msg_type="status", expects_reply=True)
        self.assertTrue(self.core.reserve(m, self.core.route(m)))
        self.core.finish(m["id"], "review")
        self.assertIsNone(self.core.route(m))
        self.assertFalse(self.core.finish(m["id"], "delivered"))

    def test_busy_owner_retained_and_only_parent_closed(self):
        m = self.mail()
        n = self.mail(reply_to=m["id"])
        self.assertTrue(self.core.reserve(m, self.core.route(m)))
        self.core.finish(m["id"], "busy")
        self.core.bind(m["id"], BRAVO, "agy")
        self.assertEqual(self.core.route(m)["session_id"], ALPHA)
        self.assertFalse(self.core.reserve(n, self.core.route(n)))
        self.mail("codex", "agy", reply_to=m["id"])
        self.core.reconcile()
        self.assertEqual(self.core.delivery(m["id"])["state"], "handled")
        self.assertTrue(self.core.reserve(n, self.core.route(n)))
        self.core.unregister(BRAVO)
        self.assertFalse(self.core.ready(n["id"], BRAVO))
        self.core.seed(CONFIG)
        self.assertIsNone(self.core.route(n))

    def test_reply_while_preflight(self):
        m = self.mail()
        self.core.reserve(m, self.core.route(m))
        self.assertTrue(self.core.ready(m["id"], ALPHA))
        self.mail("codex", "agy", reply_to=m["id"])
        self.assertFalse(self.core.ready(m["id"], ALPHA))
        current = self.store.read_message(m["id"], agent_id="codex")
        self.assertFalse(current["is_read"] or current["is_acked"] or current["is_archived"])

    def test_router_auto_and_single_manual_handoff(self):
        direct = self.mail(target_session=HUB)
        choice = self.core.route(direct)
        self.assertEqual((choice["reason"], choice["session_id"]), ("router-delegation", ALPHA))
        self.core.reserve(direct, choice)
        self.core.finish(direct["id"], "delivered")
        self.assertIsNone(self.core.route(direct))
        for completed in [True, False]:
            m = self.mail(subject="unknown", target_session=HUB)
            mid = m["id"]
            self.assertTrue(self.core.reserve(m, self.core.route(m)))
            if completed:
                self.core.finish(mid, "delivered")
            self.core.delegate(mid, BRAVO, HUB)
            if not completed:
                self.core.finish(mid, "delivered")
            with self.assertRaises(ValidationError):
                self.core.delegate(mid, ALPHA, HUB)
            self.assertEqual(self.core.owner(m), BRAVO)
            self.assertTrue(self.core.reserve(m, self.core.route(m)))
            self.core.finish(mid, "delivered")
            self.assertIsNone(self.core.route(m))
            self.assertEqual(self.store.get_thread(mid)["count"], 1)

    def test_router_cannot_redirect_explicit_worker(self):
        m = self.mail(target_session=ALPHA)
        self.core.bind(m["id"], BRAVO, "agy")
        self.assertTrue(self.core.reserve(m, self.core.route(m)))
        with self.assertRaises(ValidationError):
            self.core.delegate(m["id"], BRAVO, HUB)

    def test_cli_register_send_reply_unbind_revoke(self):
        with (
            patch.dict(os.environ, CODEX_THREAD_ID=ALPHA),
            patch("agent_mail.desktop.verify_codex", return_value=True),
        ):
            reg = self.command(
                "session",
                "register",
                "--desktop",
                "--as",
                "codex",
                "--workspace",
                str(self.home),
                "--repo",
                "a",
                "--keywords",
                "alpha, c",
            )
            self.assertEqual(reg["keywords"], ["alpha", "c"])
            sent = self.command(
                "send", "--from", "codex", "--to", "agy", "--subject", "hi", "--body", "body"
            )
            self.assertEqual(self.core.owner(self.mail(subject="unknown", reply_to=sent["id"])), ALPHA)
            root = self.mail()
            self.command("reply", root["id"], "--from", "codex", "--body", "yes")
            self.assertEqual(self.core.owner(root), ALPHA)
            self.command("session", "unbind", "--as", "codex", "--thread", root["id"])
            self.assertEqual(self.core.owner(root), "")
            self.command("session", "unregister", "--as", "codex", "--desktop", "--session", ALPHA)
            self.assertNotIn(ALPHA, self.core.sessions())

    def test_no_implicit_enrollment_or_binding_on_failed_verification(self):
        with (
            patch.dict(os.environ, CODEX_THREAD_ID=ALPHA),
            patch("agent_mail.desktop.verify_codex", return_value=False),
        ):
            self.command(
                "session",
                "register",
                "--desktop",
                "--as",
                "codex",
                "--workspace",
                str(self.home),
                ok=False,
            )
            self.assertEqual(self.core.sessions()[ALPHA]["origin"], "legacy")
            self.core.register(ALPHA, self.home)
            receipt = self.command(
                "send", "--from", "codex", "--to", "agy", "--subject", "hi", "--body", "once"
            )
            self.assertEqual(self.store.get_thread(receipt["id"])["count"], 1)
            self.assertFalse(self.core.status()["bindings"])
        with patch.dict(os.environ, CODEX_THREAD_ID=""):
            after_send(self.store, self.mail("codex", "agy"))
        self.assertFalse(self.core.status()["bindings"])

    def test_readonly_and_exact_delegation_lookup(self):
        m = self.mail(target_session=HUB)
        self.assertTrue(self.core.reserve(m, self.core.route(m)))
        result = self.command("session", "list", "--desktop", "--as", "codex", "--message", m["id"])
        self.assertEqual(result["delegation"], {"router": HUB, "worker": ALPHA})
        self.assertEqual(result["delivery"]["mid"], m["id"])
        self.assertTrue(Desktop(self.store, "codex", readonly=True).configured())
        self.assertFalse(Desktop(self.store, "agy", readonly=True).configured())
        self.command("session", "list", "--desktop", "--as", "agy", "--message", m["id"], ok=False)
        self.command(
            "session", "list", "--desktop", "--as", "codex", "--message", m["id"][:12], ok=False
        )

    def test_router_cli_requires_current_verified_hub(self):
        m = self.mail(subject="unknown")
        self.assertTrue(self.core.reserve(m, self.core.route(m)))
        self.core.finish(m["id"], "delivered")
        args = ("session", "delegate", "--as", "codex", "--message", m["id"], "--to", ALPHA)
        with patch.dict(os.environ, CODEX_THREAD_ID=BRAVO):
            self.command(*args, ok=False)
        with (
            patch.dict(os.environ, CODEX_THREAD_ID=HUB),
            patch("agent_mail.desktop.verify_codex", return_value=True),
        ):
            self.command(*args)
            self.command(*args, ok=False)
        self.assertEqual(self.core.delivery(m["id"])["state"], "delegated")
