"""Opt-in access to a team's GitHub project without touching mail or the browser."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from agent_mail import cli, github_auth, hub, mailboxes
from agent_mail.store import ValidationError
from tests.test_hub import ENV, REPO, ROOT, remote

COMMENT = ("discussions", "3", "--action", "comment", "--body-file", "-")
POST = (*COMMENT, "--publish-as", "bob")


class HubAccess(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "mailboxes.json"
        self.mount()
        self.info = dict(full_name=REPO, archived=False, visibility="private", id=51,
                         has_issues=True, has_discussions=True, default_branch="main")
        self.enter(patch.dict(os.environ, {}, clear=True))
        self.enter(patch.object(mailboxes, "config", return_value=self.path))
        self.key = self.enter(patch.object(github_auth, "token", return_value="fixture_secret"))
        self.net = self.enter(patch.object(hub, "request", side_effect=self.api))

    def enter(self, context):
        self.addCleanup(context.stop)
        return context.start()

    def mount(self, **changes):
        box = dict(alias="work", me="human@bob", repository=REPO, repository_id="51",
                   enabled=True, peers=["codex@bob"], store_id="B"*26, github_auth="keychain")
        box.update(changes)
        self.path.write_text(json.dumps({"work": box}))

    def api(self, path, token, data=None, *, writing=False):
        if path == ROOT:
            return self.info
        return remote(path, token, data, writing=writing)

    def run_cli(self, *args, alias="work", ok=True):
        out = io.StringIO()
        with redirect_stdout(out), patch("sys.stdin", io.StringIO("preview")), \
                patch.object(cli, "MailStore", side_effect=AssertionError("mail access")):
            status = cli.main(["hub", alias, *args, "--json"])
        self.assertEqual(status, 0 if ok else 1, out.getvalue())
        self.assertNotIn("fixture_secret", out.getvalue())
        return json.loads(out.getvalue())

    def writes(self):
        return [c for c in self.net.call_args_list if c.kwargs.get("writing")]

    def test_policy_restricts_reads_and_publishing_before_keychain(self):
        self.mount(hub_levels=dict(issues="off", discussions="read"))
        self.run_cli("issues", ok=False)
        self.run_cli(*POST, ok=False)
        self.key.assert_not_called()
        self.assertEqual(self.run_cli("access")["issues"], "off")
        self.assertTrue(self.run_cli("discussions", "3")["items"])
        self.assertFalse(self.writes())

    def test_configure_validates_new_grant_before_storage(self):
        os.environ["GITHUB_TOKEN"] = "new_secret"
        with patch.object(github_auth, "_security") as security, patch("sys.platform", "darwin"):
            self.net.side_effect = [dict(login="bob"), self.info, dict(errors=[dict(type="FORBIDDEN")])]
            with self.assertRaises(ValidationError):
                github_auth.configure("work", keychain=True, levels=dict(issues="off", discussions="read"))
            security.assert_not_called()
        self.assertNotIn("hub_levels", mailboxes.get("work"))
        self.net.side_effect = self.api
        result = github_auth.configure("work", levels=dict(issues="off", discussions="write"))
        self.assertEqual(result["write"], "not_tested")
        self.assertEqual(mailboxes.get("work")["hub_levels"]["discussions"], "write")
        self.assertEqual(self.net.call_args.args[1], "new_secret")
        self.assertNotIn("new_secret", self.path.read_text() + str(result))
        self.key.assert_not_called()
        self.assertFalse(self.writes())

    def test_binding_change_after_probe_aborts_save(self):
        from agent_mail.hub_access import settings
        def changed(path, *args, **kwargs):
            if path == "graphql":
                self.mount(repository_id="52")
            return self.api(path, *args, **kwargs)
        self.net.side_effect = changed
        box = mailboxes.get("work")
        with self.assertRaises(ValidationError):
            settings(box, dict(action="hub-settings", store_id=box["store_id"], identity=box["me"],
                               repository=REPO, levels=dict(issues="off", discussions="read"), previous=None))
        self.assertNotIn("hub_levels", mailboxes.get("work"))

    def test_read_and_probe(self):
        self.assertTrue(self.run_cli("discussions", "3")["comments"])
        self.assertEqual(self.run_cli("issues", "7")["items"][0]["number"], 7)
        status = self.run_cli("access")
        self.assertEqual((status["issues"], status["discussions"], status["write"]),
                         ("readable", "readable", "not_tested"))
        self.assertIn("nodes{number", self.net.call_args.args[2]["query"])
        self.assertNotIn("body", self.net.call_args.args[2]["query"])
        self.assertFalse(self.writes())
        self.assertTrue(all(c.args[1] == "fixture_secret" for c in self.net.call_args_list))

    def test_denied_partial_graphql_result_and_disabled_feature(self):
        self.info["has_issues"] = False
        def denied(path, *args, **kwargs):
            if path == "graphql":
                return dict(errors=[dict(type="FORBIDDEN", message="fixture_secret")],
                            data=dict(repository=dict(discussions=dict(totalCount=5))))
            return self.api(path, *args, **kwargs)
        self.net.side_effect = denied
        status = self.run_cli("access")
        self.assertEqual((status["issues"], status["discussions"]), ("disabled", "forbidden"))
        self.assertIn("Discussions", status["hint"])
        self.assertEqual(self.net.call_count, 3)
        self.assertIn("Discussions", self.run_cli(*POST, ok=False)["message"])
        self.assertFalse(self.writes())

    def test_preview_and_bad_arguments_never_get_a_credential(self):
        self.assertFalse(self.run_cli(*COMMENT)["published"])
        for args in (("access", "--action", "create"), ("issues", "--page", "-1"),
                     ("discussions", "--publish-as", "bob"), (*COMMENT, "--publish-as", "ann")):
            self.run_cli(*args, ok=False)
        self.net.assert_not_called()
        self.key.assert_not_called()

    def test_closed_on_mount_or_identity_changes(self):
        for state in (dict(enabled=False), dict(mounting=True), dict(observe=True),
                      dict(me="alice", peers=["other"])):
            self.mount(**state)
            self.run_cli(*POST, ok=False)
        self.key.assert_not_called()
        self.mount(me="human@eve", peers=["codex@eve"])
        self.run_cli("issues", ok=False)
        self.assertEqual(self.net.call_count, 1)
        self.mount()
        for field, value in (("id", 52), ("visibility", "public"), ("full_name", "other/team"),
                             ("default_branch", "other"), ("archived", True)):
            with patch.dict(self.info, {field: value}):
                self.run_cli(*POST, ok=False)
        self.assertFalse(self.writes())

    def test_binding_change_after_fetch_blocks_mutation(self):
        def changed(path, *args, **kwargs):
            if path == "graphql":
                self.mount(repository_id="52")
            return self.api(path, *args, **kwargs)
        self.net.side_effect = changed
        self.assertIn("变更", self.run_cli(*POST, ok=False)["message"])
        self.assertFalse(self.writes())

    def test_publish_once_and_unknown_result_never_retried(self):
        self.assertTrue(self.run_cli(*POST)["published"])
        self.assertEqual(len(self.writes()), 1)
        self.net.reset_mock()
        def uncertain(path, *args, **kwargs):
            if kwargs.get("writing"):
                raise ValidationError(hub.UNCERTAIN)
            return self.api(path, *args, **kwargs)
        self.net.side_effect = uncertain
        self.assertEqual(self.run_cli(*POST, ok=False)["message"], hub.UNCERTAIN)
        self.assertEqual(len(self.writes()), 1)

    def test_dedicated_grant_never_falls_back(self):
        with patch.dict(os.environ, ENV):
            self.run_cli("issues")
            self.assertEqual(self.net.call_args.args[1], "read_only")
            self.run_cli(*POST)
            self.assertEqual(self.net.call_args.args[1], "write_only")
            del os.environ["AMAIL_HUB_WRITE_TOKEN"]
            self.run_cli(*POST, ok=False)
            self.net.side_effect = hub.PermissionDenied("denied")
            self.run_cli("issues", ok=False)
        self.key.assert_not_called()

    def test_legacy_access_and_no_credential(self):
        self.run_cli("issues", alias=REPO)
        self.assertEqual(self.net.call_args.args[1], "")
        self.run_cli("discussions", alias=REPO, ok=False)
        self.run_cli("access", alias=REPO, ok=False)
        self.key.assert_not_called()
        self.key.return_value = None
        self.assertIn("mailbox auth", self.run_cli("issues", ok=False)["message"])

    def test_no_implicit_cross_repo_token(self):
        with patch.dict(os.environ, dict(ENV, AMAIL_HUB_REPO="other/project")):
            self.run_cli("issues")
            self.assertTrue(all(c.args[1] == "fixture_secret" for c in self.net.call_args_list))

    def test_graphql_rate_limit_is_not_permission_denied(self):
        self.net.side_effect = [dict(login="bob"), self.info, [],
                                dict(errors=[dict(type="RATE_LIMITED")])]
        self.assertIn("限流", self.run_cli("access", ok=False)["message"])
        self.assertEqual(self.net.call_count, 4)

    def test_issue_comment_and_alias_restrictions(self):
        with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
            self.run_cli("branches", ok=False)
        self.key.assert_not_called()
        self.run_cli("issues", "7", "--action", "comment", "--body-file", "-", "--publish-as", "bob")
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.writes()[0].args[0], ROOT + "/issues/7/comments")


class HubHttp(unittest.TestCase):
    def test_http_rate_limit_is_not_permission_denied(self):
        with patch("urllib.request.build_opener") as opener:
            for headers, expected in (({"Retry-After": "10"}, ValidationError),
                                      ({"X-RateLimit-Remaining": "0"}, ValidationError),
                                      ({}, hub.PermissionDenied)):
                opener.return_value.open.side_effect = HTTPError("test", 403, "denied", headers, None)
                with self.assertRaises(ValidationError) as exc:
                    hub.request("user", "fixture_secret")
                self.assertIs(type(exc.exception), expected)
