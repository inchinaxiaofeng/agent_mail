"""No external accounts. Run actual CLI, local mail and signed bare Git exchanges."""

import io
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from unittest.mock import patch

from agent_mail import cli, desktop, invitations, waiting
from agent_mail.store import MailStore, ValidationError
from tests import test_coordination as base
from tests import test_team_desktop as team


def run_invite(home, actor, *args, ok=True, confirm=False):
    out = io.StringIO()
    prefix = ["--home", str(home)] if home else ["--mailbox", "work"]
    with redirect_stdout(out):
        rc = cli.main(
            prefix + ["--json", "invite", *args, "--as", actor] + (["--confirm"] if confirm else [])
        )
    if ok != (rc == 0):
        raise AssertionError(out.getvalue())
    return json.loads(out.getvalue())


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, AGENT_MAIL_AGENT="")
        env.start()
        self.addCleanup(env.stop)
        self.store = MailStore(tmp.name)
        self.store.init()
        self.open = (
            "open",
            "--subject",
            "test",
            "--to",
            "agy",
            "--scope",
            "mac,linux",
            "--ttl",
            "1h",
        )

    def cmd(self, agent, *args, **kw):
        return run_invite(self.store.home, agent, *args, **kw)

    def start(self):
        return self.cmd("codex", *self.open, confirm=True)["id"]

    def test_voluntary(self):
        self.assertTrue(self.cmd("codex", *self.open)["preview"])
        self.assertFalse(list(self.store._iter_messages()))
        mid = self.start()
        self.cmd("codex", *self.open, confirm=True, ok=False)
        self.assertEqual(len(self.cmd("agy", "list").get("items", [])), 1)
        self.assertFalse(self.cmd("cc", "list").get("items", []))
        self.cmd("cc", "accept", mid, confirm=True, ok=False)
        self.cmd("codex", "accept", mid, confirm=True, ok=False)
        self.cmd("agy", "defer", mid, confirm=True)
        self.cmd("agy", "accept", mid, "--ttl", "2h", ok=False)
        self.cmd("agy", "accept", mid, "--ttl", "30m", confirm=True)
        self.cmd("agy", "narrow", mid, "--scope", "mac", confirm=True)
        self.cmd("agy", "narrow", mid, "--scope", "linux,mac", confirm=True, ok=False)
        self.assertEqual(self.cmd("codex", "status", mid)["claim"], ["mac"])
        self.cmd("codex", "leave", mid, confirm=True, ok=False)
        self.cmd("agy", "leave", mid, confirm=True)
        self.assertFalse(self.cmd("codex", "list").get("items", []))
        self.assertFalse(self.cmd("agy", "status", mid).get("claim"))
        self.cmd("agy", "accept", mid, confirm=True, ok=False)
        rows = list(self.store._iter_messages())
        self.assertEqual(len(rows), 5)
        self.assertTrue(
            all(r.thread_id == mid and (r.reply_to == mid or r.id == mid) for r in rows)
        )
        self.assertFalse(self.store.read_message(mid, agent_id="agy")["is_read"])
        self.assertIsNone(
            desktop.Desktop(self.store, "agy").route(self.store.read_message(mid, agent_id="agy"))
        )

    def test_cancel_decline_expire_and_complete(self):
        for role, op in [("codex", "cancel"), ("agy", "decline"), ("agy", "finish")]:
            mid = self.start()
            if op == "finish":
                self.cmd("agy", "accept", mid, confirm=True)
            self.cmd(role, op, mid, confirm=True)
            self.assertEqual(self.cmd("codex", "status", mid)["state"], op)
            self.cmd("agy", "accept", mid, ok=False)
        mid = self.start()
        self.cmd("agy", "accept", mid, "--ttl", "5m", confirm=True)
        with patch.object(time, "time", return_value=time.time() + 330):
            state = self.cmd("agy", "status", mid)
            self.assertEqual(state["state"], "expired")
            self.assertFalse(state.get("claim"))

    def test_bad_peer_scope_foreign_replies_and_concurrent_accept(self):
        for peer in ("cc,agy", "all", "agy:router", "codex", "agy@foreign"):
            self.cmd("codex", "open", "--subject", "test", "--to", peer, "--scope", "x", ok=False)
        mid = self.start()
        root, _ = self.store._resolve_message(mid)
        self.store.send_message(
            "cc",
            ["codex"],
            root.subject,
            root.body.replace('"open"', '"cancel"'),
            msg_type="status",
            reply_to=mid,
        )
        self.assertEqual(self.cmd("codex", "status", mid)["state"], "open")
        args = cli._build_parser().parse_args(["invite", "accept", mid, "--as", "agy", "--confirm"])

        def accept(_):
            try:
                return bool(invitations.dispatch(self.store, args))
            except ValidationError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(accept, range(2))), 1)


class WaitLimits(unittest.TestCase):
    setUp = base.InternalWait.setUp
    state = base.InternalWait.state

    def response(self):
        return self.store.send_message(
            "agy", ["codex"], "reply", "42", msg_type="status", reply_to=self.mid
        )

    @patch.object(desktop, "verify_codex", return_value=True)
    def test_stop_queued(self, _):
        answer = self.response()
        self.assertTrue(self.core.reserve(answer, self.core.route(answer)))
        with self.assertRaises(ValidationError):
            waiting.status(self.store, "codex", self.mid, cancel=True)
        self.assertTrue(self.core.finish(answer["id"], "busy"))
        self.assertEqual(
            waiting.status(self.store, "codex", self.mid, cancel=True)["state"], "cancelled"
        )
        self.assertIsNone(self.core.route(answer))
        self.assertEqual(self.state(), "cancelled")
        self.assertFalse(self.store.read_message(answer["id"], agent_id="codex")["is_read"])

    @patch.object(desktop, "verify_codex", return_value=True)
    def test_timeout(self, _):
        with patch.dict(os.environ, CODEX_THREAD_ID="other"), self.assertRaises(ValidationError):
            waiting.status(self.store, "codex", self.mid, cancel=True)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                cli.main(
                    [
                        "--home",
                        str(self.store.home),
                        "wait",
                        self.mid,
                        "--as",
                        "codex",
                        "--timeout",
                        "5m",
                    ]
                ),
                0,
            )
        self.assertIn("deadline", json.loads(out.getvalue()))
        answer = self.response()
        self.assertTrue(self.core.route(answer))
        with patch.object(time, "time", return_value=time.time() + 310):
            self.assertEqual(self.state(), "expired")
            self.assertIsNone(self.core.route(answer))


class Signed(unittest.TestCase):
    setUp = team.TeamDesktop.setUp
    enable = team.TeamDesktop.enable
    question = team.TeamDesktop.question

    def test_web_verified_owner_confirm_and_stale(self):
        internal = MailStore()
        payload = {
            "op": "open",
            "store_id": self.live.box["store_id"],
            "identity": team.PEER,
            "to": team.ME,
            "subject": "UI invite",
            "scope": "mac,linux",
            "confirm": False,
        }
        self.assertTrue(invitations.web_local(internal, payload)["preview"])
        for extra in (
            {"identity": team.ME},
            {"confirm": "true"},
            {"cc": team.ME},
            {"to": "all@all"},
        ):
            with self.assertRaises(ValidationError):
                invitations.web_local(internal, {**payload, **extra})
        mid = invitations.web_local(internal, {**payload, "confirm": True})["id"]
        cancel = {
            "op": "cancel",
            "mid": mid,
            "head": mid,
            "store_id": self.live.box["store_id"],
            "identity": team.PEER,
            "confirm": True,
        }
        r = run_invite(None, team.ME, "accept", mid, confirm=True)
        with self.assertRaises(ValidationError):
            invitations.web_local(internal, cancel)
        receipt = invitations.web_local(internal, {**cancel, "head": r["id"]})
        self.assertEqual(receipt["delivery"], "verified")
        self.assertFalse(self.live.drain())
        self.assertEqual(run_invite(None, team.ME, "status", mid)["state"], "cancel")

    def test_real_signed_exchange(self):
        mid = run_invite(
            None,
            team.PEER,
            "open",
            "--to",
            team.ME,
            "--subject",
            "remote",
            "--scope",
            "gpu",
            confirm=True,
        )["id"]
        self.assertFalse(self.live.drain())
        r = run_invite(None, team.ME, "accept", mid, confirm=True)
        self.assertEqual(r["delivery"], "verified")
        self.assertEqual(r["reply_to"], mid)
        self.assertEqual(run_invite(None, team.PEER, "status", mid)["claim"], ["gpu"])
        run_invite(None, team.ME, "leave", mid, confirm=True)
        self.assertEqual(run_invite(None, team.PEER, "status", mid)["state"], "leave")
        self.assertFalse(self.live.drain())
        self.assertFalse(self.calls)

    def test_cancel_wait_no_live_fallback(self):
        q = self.question()
        waiting.status(self.live.store, team.ME, q, cancel=True)
        self.live.ask("result", kind="note", expects=False, parent=q)
        self.assertEqual(self.live.drain(), ["handled"])
        self.assertFalse(self.calls)


class SeparateMembers(unittest.TestCase):
    """Distinct stores and signing keys, shared temporary bare remote on this host."""

    def setUp(self):
        from tests.test_team import Integration

        Integration.setUp(self)

    def test_join_accept_offline_then_leave(self):
        from agent_mail.exchange import Exchange

        def second():
            return patch.dict(os.environ, HOME=str(self.root / "two"))

        def act(op, *extra):
            second_user = op in ("accept", "leave")
            alias, actor = ("two", "human@bob") if second_user else ("one", "bot@alice")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "--mailbox",
                        alias,
                        "invite",
                        op,
                        *extra,
                        "--as",
                        actor,
                        *([] if op == "status" else ["--confirm"]),
                    ]
                )
            self.assertIn(rc, (0, 3), out.getvalue())
            return json.loads(out.getvalue())

        with second(), patch.object(self.client, "github_user", return_value="bob"):
            self.client.mount("two", "org/sample", "120", "bob", self.box["store_id"])
        self.client.refresh("one")
        mid = act("open", "--to", "human@bob", "--subject", "cross-member", "--scope", "linux,mac")[
            "id"
        ]
        with second(), patch.object(self.client, "github_user", return_value="bob"):
            self.client.refresh("two")
            with patch.object(Exchange, "head", side_effect=ValidationError("offline")):
                queued = act("accept", mid, "--scope", "linux")
            self.assertEqual(queued["delivery"], "pending")
            self.assertEqual(self.client.refresh("two")["published"], 1)
            self.assertEqual(self.client.refresh("two")["published"], 0)
        self.client.refresh("one")
        current = act("status", mid)
        self.assertEqual(current["claim"], ["linux"])
        self.assertEqual(current["head"], queued["id"])
        with second(), patch.object(self.client, "github_user", return_value="bob"):
            self.assertEqual(act("leave", mid)["delivery"], "verified")
        self.client.refresh("one")
        self.assertEqual(act("status", mid)["state"], "leave")
        self.assertEqual(len([m for m in self.store._iter_messages() if m.thread_id == mid]), 3)
