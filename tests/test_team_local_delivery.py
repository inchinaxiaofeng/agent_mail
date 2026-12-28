"""Regression tests using isolated stores only. No network or real sessions."""
import concurrent.futures
import contextlib
import io
import json
import os
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError

from agent_mail import exchange, team_client as client, team_delivery as delivery
from agent_mail.store import ValidationError
from tests import test_team_live as fixtures


class LocalDelivery(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.Live()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.box, self.store, self.ask = fixture.box, fixture.store, fixture.ask
        self.identity = "helper@alice"
        self.tmp = self.store.tmp_dir
        self.box["autosync"] = True
        self.entries = patch.object(client.mb, "entries", return_value={"work": self.box})
        self.entries.start()
        self.addCleanup(self.entries.stop)
        delivery.register(self.box, self.identity, "desk", "session", default=True)
        client.refresh("work")

    def step(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return client.run(once=True, live=["work"])

    def row(self, mid):
        with delivery._database() as db:
            return db.execute("SELECT state,reason,updated FROM deliveries WHERE message_id=?",
                              (mid,)).fetchone()

    def test_local_import_needs_no_remote_roundtrip(self):
        mid = self.ask("Review?", to=self.identity)
        last = (self.tmp / "last-sync.json").stat().st_mtime_ns
        with patch.object(exchange.Exchange, "git", side_effect=OSError("offline")) as remote:
            self.assertEqual(self.step(), 0)
            self.assertEqual(self.row(mid)["state"], "offered")
            self.assertEqual(self.step(), 0)
            remote.assert_not_called()
        self.assertEqual((self.tmp / "last-sync.json").stat().st_mtime_ns, last)
        self.assertFalse(self.store.read_message(mid, agent_id=self.identity)["is_read"])

    def test_fast_probe_respects_local_retry_but_routes_new_mail(self):
        marker = self.tmp / "last-route.json"
        previous = json.loads(marker.read_text())
        now = previous["checked_at"]
        self.assertEqual(client._local_delay(self.box, ["work"], now + 5, after_poll=True), 15)
        self.assertEqual(client._local_delay(self.box, ["work"], now + 20, after_poll=True), 0)
        self.store._atomic_write_json(marker, dict(previous, retry_at=now + 15))

        def probe():
            (self.tmp / "last-sync.json").unlink()
            with patch.object(client, "_wait_live", side_effect=StopIteration), self.assertRaises(StopIteration):
                client.run(live=["work"])

        with (
            patch.dict(os.environ, AMAIL_TOKEN_WORK="scoped"),
            patch.object(client, "_route_verified", wraps=client._route_verified) as route,
        ):
            probe()
            route.assert_not_called()
            mid = self.ask("New arrival", to=self.identity)
            probe()
            route.assert_called_once()
            self.assertEqual(self.row(mid)["state"], "offered")

    def test_rate_limit_does_not_block_verified_local_offer(self):
        mid = self.ask("Already verified", to=self.identity)
        with patch.object(exchange.Exchange, "retry_at", return_value=time.time()+600), \
                patch.object(exchange.Exchange, "git") as remote:
            self.assertEqual(self.step(), 0)
            remote.assert_not_called()
        self.assertIsNotNone(self.row(mid))
        self.assertEqual(self.row(mid)["state"], "offered")

    def test_wrong_mailbox_snapshot_cannot_dispatch(self):
        mid = self.ask("Mismatched", to=self.identity)
        anchor = self.tmp / "verified.json"
        contents = json.loads(anchor.read_text())
        contents["verified_store"] = "other"
        self.store._atomic_write_json(anchor, contents)
        with patch.object(delivery, "_dispatch") as send:
            self.assertEqual(self.step(), 1)
            send.assert_not_called()
        self.assertIsNone(self.row(mid))

    def test_due_remote_poll_includes_local_delivery(self):
        mid = self.ask("Ready", to=self.identity)
        (self.tmp / "last-sync.json").unlink()
        with patch.object(client, "refresh", wraps=client.refresh) as refresh:
            self.assertEqual(self.step(), 0)
            refresh.assert_called_once_with("work")
        self.assertEqual(self.row(mid)["state"], "offered")

    def test_concurrent_consumers_and_lost_marker_do_not_replay(self):
        mid = self.ask("Once", to=self.identity)
        with patch.object(delivery, "_dispatch", return_value="offered") as send:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda _: client._route_verified(self.box, self.store), range(2)))
            (self.tmp / "last-route.json").unlink()
            self.assertEqual(self.step(), 0)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.row(mid)["state"], "offered")

    def test_pending_live_reply_survives_restart_and_flushes_once(self):
        mid = self.ask("How long?")
        retry = self.tmp / "visibility-retry.json"
        self.store._atomic_write_json(retry, {"authenticated": False, "until": int(time.time()) + 600})
        with patch.object(exchange, "_token", return_value=""), \
                patch.object(fixtures.live, "_model", return_value="12 seconds") as model:
            with patch.object(exchange.Exchange, "git", side_effect=AssertionError("network")) as remote:
                self.assertEqual(self.step(), 0)
                self.assertEqual(self.row(mid)["state"], "pending-sync")
                queued = json.loads((self.tmp / "outbox.json").read_text())
                self.assertTrue(queued)
                (self.tmp / "last-route.json").unlink()
                self.assertEqual(self.step(), 0)
                remote.assert_not_called()
            retry.unlink()
            client.refresh("work")
            self.assertEqual(self.row(mid)["state"], "replied")
            self.assertEqual(json.loads((self.tmp / "outbox.json").read_text()), {})
            replies = [m.id for m in self.store._iter_messages() if m.reply_to == mid]
            self.assertEqual(len(replies), 1)
            self.assertTrue(any(replies[0] in path for path in queued))
            model.assert_called_once()

    def test_import_during_dispatch_is_not_swallowed(self):
        initial = self.ask("First", to=self.identity)
        later = []

        def adapter(*args):
            later.append(self.ask("While dispatching", to=self.identity))
            return "offered"

        with patch.object(delivery, "_dispatch", side_effect=adapter) as send:
            client.refresh("work")
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.row(initial)["state"], "offered")
        with patch.object(delivery, "_dispatch", return_value="offered") as send:
            self.assertEqual(self.step(), 0)
            self.assertEqual(self.step(), 0)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[2]["message_id"], later[0])

    def test_timeout_is_diagnosable_without_replay_or_payload(self):
        mid = self.ask("One delivery", to=self.identity)
        with patch.object(delivery, "_dispatch", side_effect=TimeoutError("SECRET")) as send:
            client.refresh("work")
            client.refresh("work")
            self.assertEqual(send.call_count, 1)
        row = self.row(mid)
        self.assertEqual(row["state"], "review")
        self.assertIn("timeout", row["reason"])
        self.assertNotIn("SECRET", row["reason"])

    def test_replied_while_waiting(self):
        mid = self.ask("Question", to=self.identity)
        with patch.object(delivery, "_dispatch", return_value="waiting"):
            client.refresh("work")
        self.assertEqual(self.row(mid)["state"], "waiting")
        self.ask("Done", author=self.identity, to=fixtures.PEER, parent=mid, expects=False)
        with patch.object(delivery, "_dispatch") as send:
            client.refresh("work")
            send.assert_not_called()
        self.assertEqual(self.row(mid)["state"], "handled")


class TransportErrors(unittest.TestCase):
    def test_visibility_network_failure(self):
        # The signed send must remain queued and the check must fail closed.
        from agent_mail.exchange import private
        with patch("urllib.request.urlopen", side_effect=URLError("EOF SECRET")):
            with self.assertRaisesRegex(ValidationError, "GitHub") as caught:
                private({"alias": "work", "repository": "org/team"})
        self.assertNotIn("SECRET", str(caught.exception))
