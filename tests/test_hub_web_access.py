"""Exercise the same explicit, read-only Hub endpoint used by Web and Float."""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agent_mail import github_auth, hub, mailboxes
from agent_mail.web import create_server
from tests.test_hub import ENV, REPO, ROOT, URL, remote


class LocalHubAccess(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.enter(patch.dict(os.environ, HOME=home.name, USERPROFILE=home.name,
                              AMAIL_HUB_REPO="", AMAIL_HUB_TOKEN="", AMAIL_HUB_WRITE_TOKEN=""))
        self.server = create_server(home=Path(home.name) / ".agent_mail", port=0, quiet=True)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.box = dict(alias="demo", me="human@bob", repository=REPO, repository_id="77",
                        enabled=True, peers=["codex@bob"], store_id="B"*26, github_auth="keychain")
        self.info = dict(full_name=REPO, id=77, has_issues=True, has_discussions=True,
                         visibility="private", default_branch="main", archived=False)
        self.enter(patch.object(mailboxes, "entries", return_value={"demo": self.box}))
        self.key = self.enter(patch.object(github_auth, "token", return_value="fixture_key"))
        self.net = self.enter(patch.object(hub, "request", side_effect=self.github))

    def enter(self, context):
        self.addCleanup(context.stop)
        return context.start()

    def github(self, path, token, data=None, *, writing=False):
        self.assertFalse(writing)
        if path == ROOT:
            return self.info
        if path == "graphql" and "issue(number:" in data["query"]:
            obj = dict(number=7, id="I", url=URL+"/issues/7",
                       comments=dict(totalCount=0, nodes=[], pageInfo=dict(hasNextPage=False)))
            return dict(data=dict(repository=dict(nameWithOwner=REPO, issue=obj)))
        return remote(path, token, data, writing=writing)

    def post(self, kind="issues", *, status=200, origin=None, repo=REPO, **params):
        req = urllib.request.Request(
            self.base + "/api/room/hub",
            data=json.dumps(dict(repo=repo, kind=kind, **params)).encode(),
            headers={"Content-Type": "application/json", "Origin": origin or self.base,
                     "X-Amail": "room"})
        try:
            res = urllib.request.urlopen(req, timeout=4)
        except urllib.error.HTTPError as err:
            res = err
        with res:
            data = res.read().decode()
            self.assertNotIn("fixture_key", data)
            self.assertEqual(res.code, status, data)
            return json.loads(data)

    def settings(self, *, status=200, origin=True, **kwargs):
        body = dict(action="hub-settings", store_id=self.box["store_id"], identity=self.box["me"],
                    repository=REPO, levels=dict(issues="off", discussions="read"), previous=None)
        body.update(kwargs)
        headers = {"Content-Type": "application/json", "X-Amail": "mailboxes"}
        if origin:
            headers["Origin"] = self.base
        req = urllib.request.Request(self.base + "/api/mailboxes",
                                     data=json.dumps(body).encode(), headers=headers)
        try:
            response = urllib.request.urlopen(req, timeout=4)
        except urllib.error.HTTPError as err:
            response = err
        with response:
            data = response.read().decode()
            self.assertNotIn("fixture_key", data)
            self.assertEqual(response.code, status, data)
            return json.loads(data)

    def test_only_selected_probe_and_local_read_limit(self):
        report = self.settings()
        self.assertEqual((report["issues"], report["discussions"], report["write"]),
                         ("off", "readable", "not_tested"))
        self.assertTrue(report["saved"])
        self.assertEqual([c.args[0] for c in self.net.call_args_list], ["user", ROOT, "graphql"])
        self.net.reset_mock()
        self.post("issues", status=403)
        self.post("board", source="issues", number=7, status=403)
        self.net.assert_not_called()
        self.post("discussions", number=3)

    def test_owner_only_strict_input_and_observer(self):
        self.settings(origin=False, status=403)
        with patch.object(self.server, "default_agent", "codex"):
            self.settings(status=403)
        for params in [dict(identity="codex@bob"), dict(repository="wrong/project"), dict(secret="x"),
                       dict(levels=None), dict(levels={"issues":"read"}),
                       dict(levels={"issues":"owner","discussions":"off"}), dict(previous={})]:
            self.settings(status=400, **params)
        self.box["observe"] = True
        self.settings(status=400, levels=dict(issues="write", discussions="off"))
        self.key.assert_not_called()
        self.net.assert_not_called()
        self.assertTrue(self.settings()["saved"])

    def test_disabled_or_denied_keeps_previous_settings(self):
        old = dict(issues="read", discussions="off")
        self.box["hub_levels"] = old.copy()
        self.info["has_discussions"] = False
        report = self.settings(previous=old)
        self.assertFalse(report["saved"])
        self.assertEqual(report["discussions"], "disabled")
        self.info["has_discussions"] = True
        self.net.side_effect = [dict(login="bob"), self.info, dict(errors=[dict(type="FORBIDDEN")])]
        report = self.settings(previous=old)
        self.assertFalse(report["saved"])
        self.assertEqual(report["discussions"], "forbidden")
        self.assertEqual(self.box["hub_levels"], old)

    def test_turn_off_without_credentials_or_network(self):
        report = self.settings(levels={"issues":"off", "discussions":"off"})
        self.assertTrue(report["saved"])
        self.settings(status=400)
        self.post("discussions", status=403)
        self.net.assert_not_called()
        self.key.assert_not_called()

    def test_lists_details_and_board_use_only_the_matching_mailbox(self):
        with patch.dict(os.environ, dict(ENV, AMAIL_HUB_REPO="other/repo")):
            for kind, number in (("issues", 7), ("discussions", 3)):
                self.assertEqual(self.post(kind, repo=REPO.upper())["items"][0]["number"], number)
                self.assertIn("body", self.post(kind, number=number)["items"][0])
                other = "discussions" if kind == "issues" else "issues"
                with patch.dict(self.info, {"has_"+other: False}):
                    self.assertIn("items", self.post("board", source=kind, number=number))
        self.assertEqual(self.key.call_count, 6)
        self.assertTrue(all(c.args[1] == "fixture_key" for c in self.net.call_args_list))

    def test_dedicated_read_has_priority_without_fallback(self):
        with patch.dict(os.environ, ENV):
            self.post()
            self.assertTrue(all(c.args[1] == "read_only" for c in self.net.call_args_list))
            self.net.reset_mock()
            self.net.side_effect = hub.PermissionDenied("denied")
            self.post(status=403)
            self.net.assert_called_once()
            del os.environ["AMAIL_HUB_TOKEN"]
            self.assertIn("AMAIL_HUB_TOKEN", self.post(status=403)["error"])
            self.net.assert_called_once()
        self.key.assert_not_called()

    def test_disallowed_requests_do_not_read_credentials(self):
        self.post(origin="https://invalid.example", status=403)
        self.post(repo="demo", status=400)
        self.post("branches", status=400)
        self.post("issues", action="claim", status=400)
        self.post("issues", page=-1, status=400)
        self.post("board", source="branches", number=7, status=400)
        self.post("compare", issue=7, base="a"*40, budget=50, workflow=9,
                  candidates=["8:108:4", "9:109:4"], status=400)
        with patch.object(self.server, "default_agent", "other"):
            self.post(status=403)
        for state in (dict(mounting=True), dict(enabled=False)):
            with patch.dict(self.box, state):
                self.post(status=403)
        with patch.object(mailboxes, "entries", return_value={"a": self.box, "b": self.box}):
            self.post(status=403)
        self.key.assert_not_called()
        self.net.assert_not_called()

    def test_missing_grant_permission_and_binding_mismatch(self):
        self.key.return_value = None
        self.assertIn("mailbox auth", self.post(status=403)["error"])
        self.net.assert_not_called()
        self.key.return_value = "fixture_key"
        with patch.dict(self.box, me="human@alice"):
            self.post(status=400)
        for field, value in (("visibility", "public"), ("id", 78), ("default_branch", "other"),
                             ("full_name", "other/repo"), ("has_issues", False)):
            with patch.dict(self.info, {field: value}):
                self.post(status=400)
        self.assertTrue(all(c.args[0] in ("user", ROOT) for c in self.net.call_args_list))
        self.net.side_effect = [dict(login="bob"), self.info,
                                dict(errors=[dict(type="FORBIDDEN", message="fixture_key")])]
        self.assertIn("Discussions", self.post("discussions", status=403)["error"])

    def test_missing_issue_permission_names_the_requested_source(self):
        for params, denied in (({}, hub.PermissionDenied("denied")),
                               (dict(kind="board", source="issues", number=7),
                                dict(errors=[dict(type="FORBIDDEN")]))):
            self.net.side_effect = [dict(login="bob"), self.info, denied]
            self.assertIn("Issues", self.post(status=403, **params)["error"])

    def test_other_repository_never_uses_mailbox(self):
        self.net.return_value = []
        self.net.side_effect = None
        self.post(repo="other/repo")
        self.assertEqual(self.net.call_args.args[1], "")
        self.key.assert_not_called()
