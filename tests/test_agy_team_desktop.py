"""Existing agy Desktop worker. Real signatures, local Git, mocked Desktop transport."""
import unittest
from unittest.mock import patch
from agent_mail import agy_desktop as ag, team_delivery as td, team_live
from agent_mail.store import ValidationError
from tests import test_team_live as fixtures

AGY = "agy@alice"
CDX = "codex@alice"
SID = "00000000-0000-4000-8000-000000000002"
SESSION = "agy-inbox"


class ExistingDesktop(unittest.TestCase):
    setUp = fixtures.AgyLive.setUp

    def bind(self, mid=""):
        with patch.object(ag, "bind", return_value=dict(desktop_session=SID,
                          desktop_workspace=str(self.root), project="registered")):
            td.register(self.box, AGY, SESSION, "agy-desktop", desktop_session=SID,
                        default=True, client="desktop", reply_once=mid)

    def ask(self, author=CDX):
        return self.store.send_message(author, [AGY], "Topic", "Never inject mail body",
                                       msg_type="question", expects_reply=True,
                                       target_session=SESSION)["id"]

    def drain(self):
        return [r["state"] for r in td.drain(self.box, self.store, [AGY])]

    def test_existing_only_one_reply_permit(self):
        td.register(self.box, AGY, "off", "agy-live", default=True, client="cli", live_model="test")
        mid = self.ask()
        self.assertEqual(self.drain(), ["waiting"])
        self.bind(mid)
        env = {"ANTIGRAVITY_PROJECT_ID": "registered"}
        with patch.object(ag, "_workspace", return_value=self.root), \
                patch.object(ag, "_lookup", return_value=(env, "RUN_STATE_RUNNING")) as state, \
                patch.object(ag, "_bridge", return_value={"response": {}}) as rpc, \
                patch.object(team_live, "_model_agy") as model:
            self.assertEqual(self.drain(), ["waiting"])
            rpc.assert_not_called()
            state.return_value = env, "RUN_STATE_IDLE"
            self.assertEqual(self.drain(), ["queued"])
            self.assertEqual(self.drain(), [])
            rpc.assert_called_once()
            self.assertEqual(rpc.call_args.args[1:4], ("send-message", "--title=Agent Mail", SID))
            text = rpc.call_args.args[-1]
            self.assertIn("--reply-to " + mid, text)
            self.assertNotIn("Never inject mail body", text)
            self.ask()
            self.assertEqual(self.drain(), ["queued"])
            self.assertNotIn("--reply-to", rpc.call_args.args[-1])
            self.assertIn("禁止发信", rpc.call_args.args[-1])
            model.assert_not_called()

    def test_direct_legacy_requests_notify_once_without_a_reply_permit(self):
        self.bind()
        env = {"ANTIGRAVITY_PROJECT_ID": "registered"}
        with patch.object(ag, "_workspace", return_value=self.root), \
                patch.object(ag, "_lookup", return_value=(env, "RUN_STATE_IDLE")), \
                patch.object(ag, "_bridge", return_value={"response": {}}) as rpc, \
                patch.object(team_live, "_model_agy") as model:
            for kind in ("question", "review.request", "blocker", "note"):
                with self.subTest(kind=kind):
                    mid = self.store.send_message(
                        CDX, [AGY], "Topic", "Please check", msg_type=kind,
                        expects_reply=False, target_session=SESSION,
                    )["id"]
                    self.assertEqual(self.drain(), ["quiet" if kind == "note" else "queued"])
                    self.assertEqual(self.drain(), [])
                    if kind == "note":
                        rpc.assert_not_called()
                    else:
                        rpc.assert_called_once()
                        self.assertIn(mid, rpc.call_args.args[-1])
                        self.assertIn("禁止发信", rpc.call_args.args[-1])
                    rpc.reset_mock()
            model.assert_not_called()

    def test_no_historical_dispatch_or_foreign_grant(self):
        mid = self.ask("human@alice")
        with self.assertRaises(ValidationError):
            self.bind(mid)
        self.bind()
        with patch.object(ag, "_bridge") as rpc:
            self.assertEqual(self.drain(), ["quiet"])
            rpc.assert_not_called()

    def test_registration_and_busy_retry_without_remote_poll(self):
        import time
        from agent_mail import team_client as client
        mid = self.ask()
        client._route_verified(self.box, self.store)
        marker = self.store.tmp_dir / "last-route.json"
        self.assertTrue(marker.exists())
        self.bind(mid)
        self.assertFalse(marker.exists())
        with patch.object(ag, "_workspace", return_value=self.root), \
                patch.object(ag, "_lookup", return_value=None), patch.object(ag, "_bridge") as bridge:
            counts = client._route_verified(self.box, self.store)
            self.assertGreater(counts["retry_at"], time.time())
            self.assertEqual(client._local_delay(self.box, {"work"}, time.time() + 16), 0)
            bridge.assert_not_called()

    def test_archive_uncertain_and_revocation(self):
        self.bind()
        self.ask()
        env = {"ANTIGRAVITY_PROJECT_ID": "registered"}
        with patch.object(ag, "_workspace", return_value=self.root), \
                patch.object(ag, "_lookup", return_value=None) as state, \
                patch.object(ag, "_bridge", side_effect=TimeoutError) as rpc:
            self.assertEqual(self.drain(), ["waiting"])
            state.return_value = env, "RUN_STATE_IDLE"
            self.assertEqual(self.drain(), ["review"])
            self.assertEqual(self.drain(), [])
            rpc.assert_called_once()
            self.ask()
            state.return_value = {"ANTIGRAVITY_PROJECT_ID": "changed"}, "RUN_STATE_IDLE"
            self.assertEqual(self.drain(), ["review"])
            rpc.assert_called_once()


ROUTER_SID = "00000000-0000-4000-8000-000000000001"
WORKER_SID = "00000000-0000-4000-8000-000000000002"
REPLIES_SID = "00000000-0000-4000-8000-000000000003"


class AgyDesktopRouter(unittest.TestCase):
    def setUp(self):
        fixtures.AgyLive.setUp(self)
        from agent_mail import desktop, mailboxes as mb, team_desktop as bridge
        from agent_mail.store import MailStore

        internal = MailStore()
        internal.init()
        self.core = desktop.Desktop(internal, "agy")
        self.core.register(ROUTER_SID, self.root, role="router")
        self.core.register(WORKER_SID, self.root, role="worker")
        self.core.register(REPLIES_SID, self.root, role="worker", replies_only=True)
        # Register a disabled agy-live receiver to verify CLI never runs as fallback.
        td.register(self.box, AGY, "agy-live", "agy-live", default=True, client="cli", live_model="test")
        bridge.configure(mb.get("work"), AGY)
        self.box = mb.get("work")
        self.store = mb.open_box(self.box)

    def _drain(self):
        return td.drain(self.box, self.store, [AGY])

    def _meta(self):
        return {
            "response": {
                "conversationMetadata": {
                    "metadata": {
                        "workspaceUris": [self.root.resolve().as_uri()],
                        "projectId": "proj-1",
                    }
                }
            }
        }

    def test_unmatched_routes_to_router_delegates_and_binds_thread(self):
        import os
        from agent_mail import team_desktop as bridge

        env = {"ANTIGRAVITY_PROJECT_ID": "proj-1"}
        calls = []

        def fake_bridge(e, *args):
            if args[0] == "get-conversation-metadata":
                return self._meta()
            calls.append(args)
            return {"response": {}}

        mid = self.store.send_message(
            CDX, [AGY], "AgentMail topic", "Never inject body",
            msg_type="question", expects_reply=False,
        )["id"]

        with patch.object(ag, "_lookup", return_value=(env, "RUN_STATE_IDLE")), \
                patch.object(ag, "_bridge", side_effect=fake_bridge), \
                patch.object(team_live, "_model_agy") as cli_model:
            rows = self._drain()
            self.assertEqual([(r["session"], r["state"], r["reason"]) for r in rows],
                             [(ROUTER_SID, "triaged", "router")])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][:3], ("send-message", "--title=Agent Mail", ROUTER_SID))
            self.assertIn("ROUTER_INFO.md", calls[0][3])
            self.assertIn("team delegate work --as agy@alice --message " + mid, calls[0][3])
            self.assertIn("禁止自己回答业务问题", calls[0][3])
            self.assertNotIn("Never inject body", calls[0][3])

            # Non-router cannot delegate
            with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=WORKER_SID):
                with self.assertRaises(ValidationError):
                    bridge.delegate(self.box, AGY, mid, WORKER_SID)
            # Router cannot delegate to replies_only worker
            with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=ROUTER_SID):
                with self.assertRaises(ValidationError):
                    bridge.delegate(self.box, AGY, mid, REPLIES_SID)
                bridge.delegate(self.box, AGY, mid, WORKER_SID)

            rows = self._drain()
            self.assertEqual([(r["session"], r["state"], r["reason"]) for r in rows],
                             [(WORKER_SID, "completed", "router-delegation")])
            self.assertEqual(calls[1][:3], ("send-message", "--title=Agent Mail", WORKER_SID))
            self.assertEqual(self._drain(), [])

            # Follow-up on the same thread goes directly to WORKER_SID without Router
            self.store.send_message(
                CDX, [AGY], "Re: AgentMail topic", "Follow up question",
                msg_type="question", expects_reply=True, reply_to=mid,
            )
            rows = self._drain()
            self.assertEqual([(r["session"], r["state"], r["reason"]) for r in rows],
                             [(WORKER_SID, "completed", "thread-worker")])
            self.assertEqual(calls[2][:3], ("send-message", "--title=Agent Mail", WORKER_SID))
            cli_model.assert_not_called()

    def test_explicit_target_session_bypasses_router(self):
        env = {"ANTIGRAVITY_PROJECT_ID": "proj-1"}
        with patch.object(ag, "bind", return_value=dict(desktop_session=WORKER_SID,
                          desktop_workspace=str(self.root), project="proj-1")):
            td.register(self.box, AGY, SESSION, "agy-desktop", desktop_session=WORKER_SID,
                        default=False, client="desktop")
        self.store.send_message(
            CDX, [AGY], "Direct", "Direct body",
            msg_type="question", expects_reply=True, target_session=SESSION,
        )
        with patch.object(ag, "_workspace", return_value=self.root), \
                patch.object(ag, "_lookup", return_value=(env, "RUN_STATE_IDLE")), \
                patch.object(ag, "_bridge", return_value={"response": {}}) as rpc:
            rows = self._drain()
            self.assertEqual([(r["session"], r["state"], r["reason"]) for r in rows],
                             [(SESSION, "queued", "target")])
            rpc.assert_called_once()
            self.assertEqual(rpc.call_args.args[1:4], ("send-message", "--title=Agent Mail", WORKER_SID))

    def test_replied_during_final_lookup_is_not_sent(self):
        env = {"ANTIGRAVITY_PROJECT_ID": "proj-1"}
        mid = self.store.send_message(CDX, [AGY], "Direct", "Need a response?",
                                      msg_type="question", expects_reply=True)["id"]
        lookups = []
        def lookup(sid):
            lookups.append(sid)
            if len(lookups) == 2:
                self.store.send_message(AGY, [CDX], "Answer", "Already handled",
                                        msg_type="status", reply_to=mid)
            return env, "RUN_STATE_IDLE"

        with patch.object(ag, "_lookup", side_effect=lookup), patch.object(
            ag, "_bridge", return_value=self._meta()
        ) as rpc:
            self.assertEqual([r["state"] for r in self._drain()], ["handled"])
            self.assertEqual(lookups, [ROUTER_SID, ROUTER_SID])
            self.assertNotIn("send-message", [call.args[1] for call in rpc.call_args_list])

    def test_team_invite_is_passive_and_scoped(self):
        import time
        from agent_mail import discovery, quiet
        from tests.test_invites import run_invite

        mid = run_invite(None, CDX, "open", "--to", AGY, "--subject", "trial",
                         "--scope", "gpu", confirm=True)["id"]
        with patch.object(ag, "_bridge") as rpc, patch.object(team_live, "_model_agy") as model:
            self._drain()
            view = td.VerifiedInbox(self.store, AGY)
            self.assertEqual([r["id"] for r in quiet.alerts(view, [AGY], "work", time.time()+86401)], [mid])
            def hook(s):
                return discovery.hook("agy", {"hookEventName": "PreInvocation", "conversationId": s})
            self.assertFalse(hook(WORKER_SID))
            self.assertIn(mid, str(hook(ROUTER_SID)))
            self.assertFalse(hook(ROUTER_SID))
            self.assertFalse(quiet.alerts(view, [AGY], "work", time.time()+86401))
            rpc.assert_not_called()
            model.assert_not_called()

    def test_quiet_fyi_receipt_and_busy_offline_wait_locally(self):
        import time
        from agent_mail import team_client as client

        env = {"ANTIGRAVITY_PROJECT_ID": "proj-1"}
        self.store.send_message(CDX, [AGY], "FYI", "Just a note", msg_type="note", expects_reply=False)
        self.store.send_message(CDX, [AGY], "Ack", "收到", msg_type="question", expects_reply=True)
        q_mid = self.store.send_message(CDX, [AGY], "Need help", "Real question", msg_type="question", expects_reply=True)["id"]

        with patch.object(ag, "_lookup", return_value=(env, "RUN_STATE_RUNNING")) as lookup, \
                patch.object(ag, "_bridge") as rpc, \
                patch.object(team_live, "_model_agy") as cli_model:
            counts = client._route_verified(self.box, self.store)
            self.assertEqual(counts["route_states"], {"quiet": 2, "waiting": 1})
            self.assertGreater(counts["retry_at"], time.time())
            rpc.assert_not_called()
            cli_model.assert_not_called()

            # Offline also stays waiting without CLI fallback
            lookup.return_value = None
            counts = client._route_verified(self.box, self.store)
            self.assertEqual(counts["route_states"], {"waiting": 1})
            rpc.assert_not_called()
            cli_model.assert_not_called()

        # Verify clients() reports agy-router
        client_rows = td.clients(self.box, AGY)
        self.assertTrue(any(c["adapter"] == "agy-router" and c["client"] == "desktop" for c in client_rows))

    def test_agy_worker_question_answer_routes_directly(self):
        import io
        import json
        import os
        from contextlib import redirect_stdout
        from agent_mail import cli

        env = {"ANTIGRAVITY_PROJECT_ID": "proj-1"}

        def fake_bridge(e, *args):
            if args[0] == "get-conversation-metadata":
                return self._meta()
            return {"response": {}}

        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=REPLIES_SID), \
                patch.object(ag, "_lookup", return_value=(env, "RUN_STATE_IDLE")), \
                patch.object(ag, "_bridge", side_effect=fake_bridge):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main([
                    "--mailbox", "work", "send",
                    "--from", AGY, "--to", CDX,
                    "--type", "question", "--expects-reply",
                    "--subject", "Q", "--body", "2+3?", "--confirm",
                ])
            self.assertEqual(rc, 0)
            q = json.loads(out.getvalue())["id"]

        self.store.send_message(
            CDX, [AGY], "Re: Q", "5",
            msg_type="status", expects_reply=False, reply_to=q,
        )
        with patch.object(ag, "_lookup", return_value=(env, "RUN_STATE_IDLE")), \
                patch.object(ag, "_bridge", side_effect=fake_bridge) as rpc:
            rows = self._drain()
            self.assertEqual([(r["session"], r["state"], r["reason"]) for r in rows],
                             [(REPLIES_SID, "completed", "answer")])
            sent_calls = [c for c in rpc.call_args_list if c.args[1] == "send-message"]
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0].args[3], REPLIES_SID)
