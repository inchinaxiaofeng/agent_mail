"""Isolated tests for a local preference, with no external deliveries."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_mail import afk
from tests import test_web, test_codex_events, test_agy_watchdog_and_hook


class AvailabilityTests(test_web._LiveWebServerMixin, unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.server, thread, self.url = self._start_server(self.home)
        self.addCleanup(self._stop_server, self.server, thread)
        self.store = self.server.store

    def control(self, command, sender="human", origin=None, action="availability", **fields):
        body = dict(from_agent=sender, availability_command=command, **fields)
        headers = {"Origin": origin or self.url, "Content-Type": "application/json",
                   "X-Agent-Mail-Action": action}
        code, _, raw = self._request_raw(self.url, "POST", "/api/messages",
                                         json.dumps(body).encode(), headers)
        return code, json.loads(raw)

    def test_compose_and_cli_share_only_this_home(self):
        self.assertFalse(afk.status(self.home)["enabled"])
        code, result = self.control("/afk:on")
        self.assertEqual(code, 200)
        self.assertTrue(result["enabled"])
        self.assertEqual(self.control("/afk:on")[1], result)
        self.assertEqual(self._request_json(self.url, "GET", "/api/overview")[1]["afk"], result)
        self.assertFalse(afk.status(self.home / "elsewhere")["enabled"])
        cli = [sys.executable, "-B", "-m", "agent_mail"]
        def run(*args):
            return json.loads(subprocess.check_output(cli + list(args) + ["--home", str(self.home), "--json"]))
        self.assertTrue(run("afk", "status")["enabled"])
        self.assertFalse(run("/afk:off")["enabled"])
        self.assertFalse(self.control("/afk:off")[1]["enabled"])
        self.assertTrue(run("/afk:on")["enabled"])
        self.assertFalse(self.control("/afk:off")[1]["enabled"])
        self.assertFalse(list(self.store.messages_dir.rglob("*.md")))

    def test_exact_and_local_only(self):
        for value in ("afk", "afk:on", "/afk", "/back", "我睡觉了", "afk:turn",
                      "讨论 /afk:on", "/afk:on /afk:off", "/AFK:ON", ["/afk:on"]):
            self.assertEqual(self.control(value)[0], 400)
        for overrides in [dict(sender="agy"), dict(origin="https://example.org"), dict(action="")]:
            self.assertEqual(self.control("/afk:on", **overrides)[0], 403)
        self.assertEqual(self.control("/afk:on", subject="task")[0], 400)
        self.assertFalse(afk.status(self.home)["enabled"])

    def test_stale_web_client_does_not_send_control_mail(self):
        body = dict(from_agent="human", to=["agy"], subject="今晚睡觉了", refs=["/afk:on"])
        headers = {"Origin": self.url, "Content-Type": "application/json"}
        code, _, _ = self._request_raw(self.url, "POST", "/api/messages",
                                       json.dumps(body).encode(), headers)
        self.assertEqual(code, 400)
        self.assertFalse(self.store.list_inbox("agy"))
        self.assertFalse(afk.status(self.home)["enabled"])

    def test_ordinary_human_compose_without_refs(self):
        body = dict(from_agent="human", to=["agy"], subject="我睡觉了", body="讨论 /afk:on")
        headers = {"Origin": self.url, "Content-Type": "application/json"}
        code, _, _ = self._request_raw(self.url, "POST", "/api/messages",
                                       json.dumps(body).encode(), headers)
        self.assertEqual(code, 201)
        self.assertFalse(afk.status(self.home)["enabled"])

    def test_mail_is_data_including_single_turn_ref(self):
        for sender in ("agy", "human"):
            code, result = self._request_json(self.url, "POST", "/api/messages",
                dict(from_agent=sender, to=["codex"], subject="/afk:on", body="/afk:on",
                     refs=["afk:turn", "/afk:on"]))
            self.assertEqual(code, 201)
            self.assertIn("afk:turn", result["message"]["refs"])
            self.assertFalse(afk.status(self.home)["enabled"])

    def test_agy_mid_turn_both_transitions(self):
        hook = test_agy_watchdog_and_hook.mail_hook
        payload = dict(hookEventName="PreInvocation", invocationNum=5,
                       artifactDirectoryPath=str(self.home / "session"))
        def event():
            return hook.dispatch_hook(payload, self.store)
        self.assertEqual(event(), {})
        afk.switch(self.home, "/afk:on")
        self.assertIn(afk.NOTICE, str(event()))
        self.assertEqual(event(), {})
        afk.switch(self.home, "/afk:off")
        self.assertIn("已关闭", str(event()))
        self.assertEqual(event(), {})

    def test_codex_notice_follows_local_state(self):
        events = test_codex_events.events
        with patch.object(events, "private_server") as srv:
            inbox = unittest.mock.Mock(store=self.store, sessions={"sid": {"project": "test"}})
            send = srv.return_value.__enter__.return_value.send
            for switch in ("/afk:on", "/afk:off"):
                afk.switch(self.home, switch)
                mid = self.store.send_message("agy", "codex", "/afk:on", "data")["id"]
                events.deliver(inbox, dict(session="sid", id=mid, action="dispatch"), "mock")
                self.assertEqual(afk.NOTICE in send.call_args.args[-1], switch == "/afk:on")
