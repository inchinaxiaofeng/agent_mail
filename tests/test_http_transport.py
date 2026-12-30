"""Unit and integration tests for Transport Abstraction + HTTP+SQLite WAL backend."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_mail import mailbox_api, mailboxes as mb, publish, team, team_client, team_signing
from agent_mail.exchange import Exchange, GitBareTransport, SyncEngine
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.http_server import create_server
from agent_mail.http_transport import HttpSqliteTransport
from agent_mail.ids import generate_id, sanitize_token
from agent_mail.models import Message
from agent_mail.store import ValidationError
from agent_mail.team_delivery import VerifiedInbox
from agent_mail.transport import (
    content_digest,
    get_transport,
    is_valid_digest,
    verify_digest,
)


def _start_server(db_path: Path, *, token: str | None = None):
    server = create_server(db_path, host="127.0.0.1", port=0, token=token, quiet=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


class TestDigestAndFactory(unittest.TestCase):
    def test_content_and_verify_digest_both_schemes(self):
        raw = b"hello agent mail\n"
        sha256_d = content_digest(raw, scheme="sha256")
        git_d = content_digest(raw, scheme="git-sha1")

        self.assertTrue(sha256_d.startswith("sha256:"))
        self.assertEqual(len(sha256_d), 7 + 64)
        self.assertEqual(len(git_d), 40)

        self.assertTrue(is_valid_digest(sha256_d))
        self.assertTrue(is_valid_digest(git_d))
        self.assertFalse(is_valid_digest("md5:1234"))
        self.assertFalse(is_valid_digest("not-a-digest"))

        self.assertTrue(verify_digest(raw, sha256_d))
        self.assertTrue(verify_digest(raw, git_d))
        self.assertFalse(verify_digest(b"tampered", sha256_d))
        self.assertFalse(verify_digest(b"tampered", git_d))

    def test_get_transport_factory(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = type("S", (), {"tmp_dir": Path(tmp)})()
            git_box = {"repository": "org/repo", "store_id": generate_id()}
            self.assertIsInstance(get_transport(git_box, store), GitBareTransport)

            http_box = {
                "repository": "org/repo",
                "store_id": generate_id(),
                "transport": {"kind": "http-sqlite", "endpoint": "http://127.0.0.1:9999"},
            }
            self.assertIsInstance(get_transport(http_box, store), HttpSqliteTransport)


class TestHttpSqliteTransport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "mailboxes.sqlite3"
        self.token = "test-secret-token-123"
        self.server, self.server_thread = _start_server(self.db_path, token=self.token)
        self.addCleanup(_stop_server, self.server, self.server_thread)

        self.home_alice = self.root / "home_alice"
        self.home_bob = self.root / "home_bob"
        self.home_alice.mkdir(mode=0o700)
        self.home_bob.mkdir(mode=0o700)

        self.store_id = generate_id()
        self.transport_cfg = {
            "kind": "http-sqlite",
            "endpoint": self.server.url,
            "auth_ref": "AMAIL_TEST_TOKEN",
        }
        self._env_patch = patch.dict(os.environ, {"AMAIL_TEST_TOKEN": self.token})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._win_patch = patch.object(publish, "WINDOW", 0)
        self._win_patch.start()
        self.addCleanup(self._win_patch.stop)

    def _bind_team(self, home: Path, owner: str, agents: list[str], *, bootstrap: bool = False):
        with patch.object(Path, "home", return_value=home):
            me = f"human@{owner}"
            peers = [f"{a}@{owner}" for a in agents]
            box = mb.bind(
                "teambox",
                "acme/team-mail",
                "424242",
                me,
                peers,
                store_id=self.store_id,
                local_agents=peers,
                transport=self.transport_cfg,
            )
            mb.sync(box, pull_only=not bootstrap, bootstrap=bootstrap)
            ann = team.announce(box)
            self.assertEqual(ann["delivery"], "verified")
            return box

    def test_signed_multi_agent_end_to_end_and_verified_inbox(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        box_b = self._bind_team(self.home_bob, "bob", ["agy"], bootstrap=False)

        # Alice pulls Bob's profile announcement.
        with patch.object(Path, "home", return_value=self.home_alice):
            pull_a = mb.sync(box_a, pull_only=True)
            self.assertEqual(pull_a["received"], 1)
            self.assertEqual(pull_a["unsigned"], 0)

            # codex@alice sends a signed message to agy@bob.
            store_a = mb.open_box(box_a)
            sent = store_a.send_message(
                "codex@alice",
                ["agy@bob"],
                "Task Handoff",
                "Please review the transport PoC.",
                msg_type="handoff",
            )
            self.assertEqual(sent["delivery"], "verified")

        # Bob refreshes via team_client._refresh_remote (uses check_head()).
        with patch.object(Path, "home", return_value=self.home_bob):
            refreshed = team_client._refresh_remote("teambox")
            self.assertEqual(refreshed["received"], 1)
            self.assertEqual(refreshed["unsigned"], 0)

            # VerifiedInbox accepts sha256: digests in verified.json.
            store_b = mb.open_box(box_b)
            inbox = VerifiedInbox(store_b, identity="agy@bob")
            self.assertIn(sent["id"], inbox.messages)
            msg, _ = inbox.messages[sent["id"]]
            self.assertEqual(msg.from_agent, "codex@alice")
            self.assertEqual(msg.body.strip(), "Please review the transport PoC.")

            # Second refresh when head is unchanged does zero pulls.
            idle = team_client._refresh_remote("teambox")
            self.assertEqual(idle["received"], 0)
            self.assertEqual(idle["head"], refreshed["head"])

            # agy@bob replies to codex@alice.
            reply = store_b.send_message(
                "agy@bob",
                ["codex@alice"],
                "Re: Task Handoff",
                "Reviewed and approved.",
                msg_type="status",
                reply_to=sent["id"],
            )
            self.assertEqual(reply["delivery"], "verified")

        with patch.object(Path, "home", return_value=self.home_alice):
            pull_reply = mb.sync(box_a, pull_only=True)
            self.assertEqual(pull_reply["received"], 1)
            inbox_a = VerifiedInbox(mb.open_box(box_a), identity="codex@alice")
            self.assertIn(reply["id"], inbox_a.messages)

    def test_auth_required_rejects_missing_or_wrong_token(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            with patch.dict(os.environ, {"AMAIL_TEST_TOKEN": "wrong-token"}):
                tr = HttpSqliteTransport(box_a, store_a)
                with self.assertRaises(ValidationError):
                    tr.check_head()

    def test_idempotent_retry_and_409_conflict_and_digest_tamper(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            tr = HttpSqliteTransport(box_a, store_a)

            mid = generate_id()
            path = f"messages/{mid}_codex_alice_note.md"
            raw1 = b"first immutable bytes\n"
            d1 = content_digest(raw1, scheme="sha256")

            # First append -> 201 Created.
            head1, added1 = tr.append("1", {path: raw1})
            self.assertEqual(added1[path], d1)

            # Identical retry -> 200 OK (idempotent dedup, head unchanged).
            head2, added2 = tr.append(head1, {path: raw1})
            self.assertEqual(added2[path], d1)
            self.assertEqual(tr.check_head(), head1)

            # Conflicting bytes for same path -> 409 Conflict -> ValidationError.
            raw_conflict = b"different bytes for same path\n"
            with self.assertRaises(ValidationError):
                tr.append(head1, {path: raw_conflict})

            # Digest mismatch tamper on POST -> 400 Bad Request.
            bad_payload = json.dumps(
                {
                    "path": f"messages/{generate_id()}_codex_alice_note.md",
                    "digest": d1,  # wrong digest for raw_conflict
                    "content_b64": base64.b64encode(raw_conflict).decode("ascii"),
                }
            ).encode("utf-8")
            status, _, _ = tr._request(
                "POST",
                f"/v1/stores/{self.store_id}/messages",
                body=bad_payload,
                content_type="application/json",
            )
            self.assertEqual(status, 400)

    def test_unsigned_message_quarantine_and_fetch_quarantined(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            tr = HttpSqliteTransport(box_a, store_a)

            # Inject an unsigned message directly onto the server (no amail:key/sig refs).
            mid = generate_id()
            msg = Message(
                id=mid,
                from_agent="codex@alice",
                to=["human@alice"],
                subject="Unsigned External Mail",
                body="Untrusted unsigned content.",
                type="note",
                thread_id=mid,
                created_at="2026-12-29T00:00:00Z",
                node="local",
                refs=[],
            )
            raw = dump_frontmatter(msg.to_frontmatter(), msg.body).encode("utf-8")
            rel_path = f"messages/{mid}_{sanitize_token(msg.from_agent)}_{sanitize_token(msg.type)}.md"
            tr.append("1", {rel_path: raw})

            # Pull quarantines it rather than admitting into messages/ or VerifiedInbox.
            res = mb.sync(box_a, pull_only=True)
            self.assertEqual(res["received"], 0)
            self.assertEqual(res["unsigned"], 1)

            inbox = VerifiedInbox(store_a)
            self.assertNotIn(mid, inbox.messages)

            # mailbox_api._quarantine lists and reads it via fetch_quarantined().
            listed = list(mailbox_api._quarantine(box_a, store_a))
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["subject"], "Unsigned External Mail")
            token = listed[0]["token"]
            self.assertTrue(token.startswith("sha256:"))

            fetched = list(mailbox_api._quarantine(box_a, store_a, token=token))
            self.assertEqual(len(fetched), 1)
            self.assertEqual(fetched[0]["body"].strip(), "Untrusted unsigned content.")

    def test_long_poll_instant_wakeup(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            tr_wait = HttpSqliteTransport(box_a, store_a)
            tr_post = HttpSqliteTransport(box_a, store_a)
            since = tr_wait.check_head()

            result_holder = {}

            def waiter():
                t0 = time.perf_counter()
                head, blobs = tr_wait.wait_events(since, wait_seconds=5.0)
                result_holder["elapsed"] = time.perf_counter() - t0
                result_holder["head"] = head
                result_holder["blobs"] = blobs

            t = threading.Thread(target=waiter)
            t.start()
            time.sleep(0.04)  # Let waiter enter Condition.wait()
            post_t0 = time.perf_counter()
            mid = generate_id()
            rel_path = f"messages/{mid}_codex_alice_note.md"
            tr_post.append(since, {rel_path: b"wake up now\n"})
            t.join(timeout=5.0)
            wakeup_latency = time.perf_counter() - post_t0

            self.assertFalse(t.is_alive())
            self.assertEqual(len(result_holder["blobs"]), 1)
            self.assertEqual(result_holder["blobs"][0].path, rel_path)
            self.assertLess(wakeup_latency, 0.2, f"Long-poll wakeup took {wakeup_latency:.3f}s")

    def test_offline_outbox_recovery_and_immutability_check(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)

            # Stop the server to simulate offline outage.
            port = self.server.server_address[1]
            _stop_server(self.server, self.server_thread)

            sent = store_a.send_message(
                "codex@alice",
                ["human@alice"],
                "Offline Note",
                "Queued while server was down.",
                msg_type="note",
            )
            self.assertEqual(sent["delivery"], "pending")
            queue = json.loads((store_a.tmp_dir / "outbox.json").read_text())
            self.assertIn(sent["id"], queue)

            # Restart server on the same port and DB.
            self.server, self.server_thread = _start_server(
                self.db_path, token=self.token
            )
            # Rebind endpoint to new ephemeral port (or same port if available).
            new_transport = dict(self.transport_cfg, endpoint=self.server.url)
            box_a = mb.update("teambox", transport=new_transport)
            # Clear publish backoff clock to simulate retry window elapsed.
            (store_a.tmp_dir / publish.CLOCK).unlink(missing_ok=True)

            recovered = mb.sync(box_a)
            self.assertEqual(recovered["published"], 1)
            self.assertEqual(recovered["pending"], 0)

            # Now tamper with the server SQLite DB directly: mutate an existing event's digest.
            conn = sqlite3.connect(str(self.db_path))
            try:
                fake_digest = "sha256:" + ("0" * 64)
                conn.execute(
                    "UPDATE events SET digest = ? WHERE store_id = ? AND seq = 1",
                    (fake_digest, self.store_id),
                )
                conn.commit()
            finally:
                conn.close()

            # Force a full snapshot check (simulate fresh anchor check or mismatch).
            anchor_path = store_a.tmp_dir / "verified.json"
            anchor = json.loads(anchor_path.read_text())
            anchor["head"] = "0"  # rewind local cursor to re-read seq 1
            anchor_path.write_text(json.dumps(anchor))
            with self.assertRaises(ValidationError):
                mb.sync(box_a, pull_only=True)

    def test_concurrent_writers_never_skip_messages(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        box_b = self._bind_team(self.home_bob, "bob", ["agy"], bootstrap=False)

        # Both sync to the same head first.
        with patch.object(Path, "home", return_value=self.home_alice):
            mb.sync(box_a, pull_only=True)
        with patch.object(Path, "home", return_value=self.home_bob):
            mb.sync(box_b, pull_only=True)

        # Bob publishes first (advancing server head without Alice knowing).
        with patch.object(Path, "home", return_value=self.home_bob):
            store_b = mb.open_box(box_b)
            msg_b = store_b.send_message("agy@bob", ["codex@alice"], "From Bob", "Hello A")
            self.assertEqual(msg_b["delivery"], "verified")

        # Alice publishes from her stale snapshot (base_head behind Bob's write).
        # Because of gap detection in append(), Alice's anchor head does not skip Bob's seq.
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            msg_a = store_a.send_message("codex@alice", ["agy@bob"], "From Alice", "Hello B")
            self.assertEqual(msg_a["delivery"], "verified")
            # Next pull MUST still receive Bob's message!
            pull = mb.sync(box_a, pull_only=True)
            self.assertIn(msg_b["id"], VerifiedInbox(mb.open_box(box_a)).messages)

    def test_server_backup_rollback_detection_fails_closed(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            sent = store_a.send_message("codex@alice", ["human@alice"], "M1", "Body 1")
            self.assertEqual(sent["delivery"], "verified")
            anchor_path = store_a.tmp_dir / "verified.json"
            before_anchor = json.loads(anchor_path.read_text())
            self.assertTrue(before_anchor.get("store_generation"))
            self.assertGreaterEqual(int(before_anchor["head"]), 2)

            # Case 1: Server backup rolled back head_seq (same generation, lower head).
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute(
                    "UPDATE stores SET head_seq = 1 WHERE store_id = ?",
                    (self.store_id,),
                )
                conn.commit()
            finally:
                conn.close()

            with self.assertRaises(ValidationError):
                mb.sync(box_a, pull_only=True)
            self.assertEqual(json.loads(anchor_path.read_text()), before_anchor)

            # Case 2: Server restored with a new store_generation UUID even at higher head_seq.
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute(
                    "UPDATE stores SET head_seq = ?, store_generation = ? WHERE store_id = ?",
                    (int(before_anchor["head"]) + 5, "00000000-0000-4000-8000-000000000000", self.store_id),
                )
                conn.commit()
            finally:
                conn.close()

            with self.assertRaises(ValidationError):
                mb.sync(box_a, pull_only=True)
            self.assertEqual(json.loads(anchor_path.read_text()), before_anchor)

    def test_v7_v8_membership_revocation_race_and_idempotent_retry(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            tr = HttpSqliteTransport(box_a, store_a)

            # Advance membership to v7.
            mv7 = tr.set_membership_version(7)
            self.assertEqual(mv7["membership_version"], 7)

            # Commit a message under v7.
            committed_path = f"messages/{generate_id()}_codex_alice_note.md"
            committed_raw = b"committed before revocation\n"
            head_v7, added_v7 = tr.append(
                tr.check_head(),
                {committed_path: committed_raw},
                expected_membership_version=7,
            )
            self.assertIn(committed_path, added_v7)

            # Revoke / advance membership to v8 via a directory message.
            rev_path = f"messages/{generate_id()}_human_alice_note.md"
            rev_raw = b"directory update to v8\n"
            head_v8, _ = tr.append(
                head_v7,
                {rev_path: rev_raw},
                expected_membership_version=7,
                membership_version=8,
            )

            # Stale v7 send after v8 MUST fail with 409 stale_membership_version.
            stale_path = f"messages/{generate_id()}_codex_alice_note.md"
            stale_raw = b"sent after revocation with stale v7\n"
            with self.assertRaises(ValidationError) as ctx:
                tr.append(head_v8, {stale_path: stale_raw}, expected_membership_version=7)
            self.assertIn("stale_membership_version", str(ctx.exception))

            # Retry of ALREADY-COMMITTED v7 message after v8 MUST succeed idempotently (200 OK).
            _, retried = tr.append(
                head_v8,
                {committed_path: committed_raw},
                expected_membership_version=7,
            )
            self.assertEqual(retried[committed_path], added_v7[committed_path])

    def test_41_42_no_rollback_hole_contiguous_seq(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            tr = HttpSqliteTransport(box_a, store_a)

            # Advance store to seq 40.
            cur = int(tr.check_head())
            while cur < 40:
                p = f"messages/{generate_id()}_codex_alice_note.md"
                tr.append(str(cur), {p: f"msg {cur + 1}\n".encode("utf-8")})
                cur = int(tr.check_head())
            self.assertEqual(cur, 40)

            # Trigger multiple failing transactions at seq 41 (conflict + stale membership).
            tr.set_membership_version(2)
            with self.assertRaises(ValidationError):
                tr.append(
                    "40",
                    {f"messages/{generate_id()}_codex_alice_note.md": b"stale\n"},
                    expected_membership_version=1,
                )
            # Duplicate path with conflicting bytes -> rolled back.
            first_ev = self.server.db.get_events(self.store_id, since=0)["events"][0]
            with self.assertRaises(ValidationError):
                tr.append("40", {first_ev["path"]: b"conflicting payload\n"})

            # Next two valid commits MUST receive contiguous seq 41 and 42 (zero hole).
            p41 = f"messages/{generate_id()}_codex_alice_note.md"
            p42 = f"messages/{generate_id()}_codex_alice_note.md"
            tr.append("40", {p41: b"seq 41\n"})
            tr.append("41", {p42: b"seq 42\n"})

            events = self.server.db.get_events(self.store_id, since=0)["events"]
            seqs = [ev["seq"] for ev in events]
            self.assertEqual(seqs, list(range(1, 43)))
            self.assertEqual(events[40]["path"], p41)
            self.assertEqual(events[41]["path"], p42)

    def test_fencing_cas_stale_overwrite_zero(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        with patch.object(Path, "home", return_value=self.home_alice):
            store_a = mb.open_box(box_a)
            tr = HttpSqliteTransport(box_a, store_a)
            key = "run/test_suite_a"

            # Initially absent -> None.
            self.assertIsNone(tr.get_fence(key))

            # V2 FAIL (epoch 2) arrives FIRST.
            ok2, resp2 = tr.put_fence(key, 2, {"verdict": "FAIL", "version": "V2"})
            self.assertTrue(ok2)
            self.assertEqual(resp2["status"], "updated")
            self.assertEqual(resp2["epoch"], 2)

            # V1 PASS (epoch 1) arrives LATE -> MUST return stale (409) and not overwrite V2 FAIL.
            ok1, resp1 = tr.put_fence(key, 1, {"verdict": "PASS", "version": "V1"})
            self.assertFalse(ok1)
            self.assertEqual(resp1["error"], "stale")
            self.assertEqual(resp1["current_epoch"], 2)
            self.assertEqual(resp1["current_value"], {"verdict": "FAIL", "version": "V2"})

            # Meanwhile, V1's audit message is still stored cleanly in append-only log.
            v1_path = f"messages/{generate_id()}_codex_alice_note.md"
            _, added = tr.append(tr.check_head(), {v1_path: b"V1 PASS audit record\n"})
            self.assertIn(v1_path, added)

            # Idempotent retry of V2 FAIL (same epoch & value) -> 200 unchanged.
            ok2_retry, resp2_retry = tr.put_fence(key, 2, {"verdict": "FAIL", "version": "V2"})
            self.assertTrue(ok2_retry)
            self.assertEqual(resp2_retry["status"], "unchanged")

            # Different value at same epoch 2 -> stale (409).
            ok2_diff, resp2_diff = tr.put_fence(key, 2, {"verdict": "PASS", "version": "V2"})
            self.assertFalse(ok2_diff)
            self.assertEqual(resp2_diff["error"], "stale")

            # Authoritative fence state remains V2 FAIL.
            cur = tr.get_fence(key)
            self.assertIsNotNone(cur)
            self.assertEqual(cur["epoch"], 2)
            self.assertEqual(cur["value"], {"verdict": "FAIL", "version": "V2"})

    def test_incremental_sync_verifies_only_delta_over_200_messages(self):
        box_a = self._bind_team(self.home_alice, "alice", ["codex"], bootstrap=True)
        box_b = self._bind_team(self.home_bob, "bob", ["agy"], bootstrap=False)

        with patch.object(Path, "home", return_value=self.home_alice):
            mb.sync(box_a, pull_only=True)
            store_a = mb.open_box(box_a)
            sent_ids = []
            for i in range(205):
                res = store_a.send_message(
                    "codex@alice",
                    ["agy@bob"],
                    f"Batch {i}",
                    f"Signed payload {i}",
                    msg_type="note",
                )
                self.assertEqual(res["delivery"], "verified")
                sent_ids.append(res["id"])

        # Bob does initial full sync to warm verified.json and sync-cache.sqlite3.
        with patch.object(Path, "home", return_value=self.home_bob):
            first_pull = mb.sync(box_b, pull_only=True)
            self.assertEqual(first_pull["received"], 205)

        # Alice sends 1 more signed message.
        with patch.object(Path, "home", return_value=self.home_alice):
            delta_sent = mb.open_box(box_a).send_message(
                "codex@alice",
                ["agy@bob"],
                "Delta 206",
                "Only this message should be parsed and verified.",
                msg_type="note",
            )
            self.assertEqual(delta_sent["delivery"], "verified")

        # Bob pulls incrementally: verify ONLY 1 message is parsed and Ed25519-verified!
        with patch.object(Path, "home", return_value=self.home_bob):
            verify_calls = []
            validate_calls = []
            orig_verify = team_signing.verify
            orig_validate = SyncEngine.validate

            def spy_verify(sid, m):
                verify_calls.append(m.id)
                return orig_verify(sid, m)

            def spy_validate(self_eng, path, raw):
                validate_calls.append(path)
                return orig_validate(self_eng, path, raw)

            with patch.object(team_signing, "verify", side_effect=spy_verify), \
                 patch.object(SyncEngine, "validate", autospec=True, side_effect=spy_validate):
                inc_pull = mb.sync(box_b, pull_only=True)

            self.assertEqual(inc_pull["received"], 1)
            self.assertEqual(verify_calls, [delta_sent["id"]])
            self.assertEqual(len(validate_calls), 1)

            # VerifiedInbox reads all 206 messages cleanly.
            inbox = VerifiedInbox(mb.open_box(box_b), identity="agy@bob")
            self.assertIn(delta_sent["id"], inbox.messages)
            for mid in sent_ids:
                self.assertIn(mid, inbox.messages)

    def test_team_signing_cryptography_and_openssl_cross_compat(self):
        if not team_signing._HAS_CRYPTOGRAPHY:
            self.skipTest("cryptography package not installed")
        with patch.object(Path, "home", return_value=self.home_alice):
            sid = generate_id()
            # Generate key with cryptography, sign with cryptography, verify with OpenSSL fallback.
            m1_id = generate_id()
            m1 = Message(
                id=m1_id,
                from_agent="codex@alice",
                to=["agy@bob"],
                subject="Crypto->OpenSSL",
                body="Cross-compat body 1",
                type="note",
                thread_id=m1_id,
                created_at="2026-12-29T00:00:00Z",
                node="local",
                refs=[],
            )
            pub1 = team_signing.sign(sid, m1, create_key=True)
            with patch.object(team_signing, "_HAS_CRYPTOGRAPHY", False):
                self.assertEqual(team_signing.verify(sid, m1), pub1)

                # Sign with OpenSSL fallback, verify with cryptography.
                m2_id = generate_id()
                m2 = Message(
                    id=m2_id,
                    from_agent="codex@alice",
                    to=["agy@bob"],
                    subject="OpenSSL->Crypto",
                    body="Cross-compat body 2",
                    type="note",
                    thread_id=m2_id,
                    created_at="2026-12-29T00:00:00Z",
                    node="local",
                    refs=[],
                )
                pub2 = team_signing.sign(sid, m2, create_key=False)
                self.assertEqual(pub1, pub2)
            self.assertEqual(team_signing.verify(sid, m2), pub2)


if __name__ == "__main__":
    unittest.main()
