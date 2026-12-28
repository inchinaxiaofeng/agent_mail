"""Local auth only. No real GitHub requests or Keychain calls."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

from agent_mail import cli, exchange
from agent_mail import github_auth as auth
from agent_mail import mailboxes as mb
from agent_mail.store import ValidationError


def metadata():
    return io.BytesIO(
        b'{"id":42,"full_name":"org/ppt","visibility":"private","default_branch":"main"}'
    )


class Credentials(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(
            os.environ,
            HOME=os.path.realpath(tmp.name),
            GITHUB_TOKEN="fixture_pat",
            AMAIL_TOKEN_PPT="",
            AMAIL_TOKEN_OTHER="",
            AGENT_MAIL_HOME="",
        )
        env.start()
        self.addCleanup(env.stop)
        self.box = mb.bind("ppt", "org/ppt", 42, "alice", ["bob"])
        self.other = mb.bind("other", "org/other", 43, "alice", ["bob"])

    def test_explicit_enable_only_for_selected_mailbox(self):
        self.assertIsNone(exchange._token(self.box))
        self.assertFalse(auth.token_configured(self.box))
        out = io.StringIO()
        with patch(
            "urllib.request.urlopen", side_effect=lambda *a, **kw: metadata()
        ) as request:
            with redirect_stdout(out):
                self.assertEqual(cli.main(["mailbox", "auth", "ppt"]), 0)
            self.assertTrue(json.loads(out.getvalue())["verified"])
            self.assertNotIn("fixture_pat", out.getvalue() + mb.config().read_text())
            self.assertIsNone(exchange._token(mb.get("other")))
            self.assertTrue(auth.token_configured(mb.get("ppt")))
            self.assertFalse(auth.token_configured(mb.get("other")))
            exchange.private(mb.get("ppt"))
            self.assertEqual(request.call_count, 2)
            for call in request.call_args_list:
                req = call.args[0]
                self.assertEqual(req.full_url, "https://api.github.com/repos/org/ppt")
                self.assertEqual(req.get_header("Authorization"), "Bearer fixture_pat")
                self.assertNotIn("Authorization", req.headers)
        with patch.dict(os.environ, AMAIL_TOKEN_PPT="scoped"):
            self.assertTrue(auth.token_configured(self.box))
            self.assertEqual(exchange._token(mb.get("ppt")), "scoped")
        with patch.dict(os.environ, GITHUB_TOKEN=""):
            self.assertFalse(auth.token_configured(mb.get("ppt")))
            self.assertIsNone(exchange._token(mb.get("ppt")))
        with patch.dict(os.environ, AMAIL_TOKEN_PPT="bad value"):
            self.assertFalse(auth.token_configured(mb.get("ppt")))
            with self.assertRaises(ValidationError):
                exchange._token(mb.get("ppt"))

    def test_keychain_background_and_no_argv_token(self):
        ok = subprocess.CompletedProcess([], 0, b"", b"")
        read = subprocess.CompletedProcess([], 0, b"fixture_pat", b"")
        with (
            patch.object(auth.sys, "platform", "darwin"),
            patch("urllib.request.urlopen", return_value=metadata()),
            patch.object(
                auth.subprocess, "run", side_effect=[ok, read, read]
            ) as security,
        ):
            auth.configure("ppt", keychain=True)
            with patch.dict(os.environ, GITHUB_TOKEN=""):
                self.assertTrue(auth.token_configured(mb.get("ppt")))
                self.assertEqual(security.call_count, 2)
                self.assertEqual(exchange._token(mb.get("ppt")), "fixture_pat")
            for call in security.call_args_list:
                self.assertNotIn(
                    "fixture_pat", str(call.args) + str(call.kwargs["env"])
                )
            self.assertNotIn("fixture_pat", mb.config().read_text())
            self.assertIsNone(exchange._token(self.other))

    def test_denied_never_falls_back_or_saves(self):
        with (
            patch.object(auth.sys, "platform", "darwin"),
            patch.object(auth, "_security") as sec,
            patch(
                "urllib.request.urlopen",
                side_effect=HTTPError(
                    "https://api.github.com/repos/org/ppt", 404, "not found", {}, io.BytesIO()
                ),
            ) as lookup,
        ):
            with self.assertRaises(ValidationError) as caught:
                auth.configure("ppt", keychain=True)
            self.assertNotIn("fixture_pat", str(caught.exception))
            self.assertEqual(lookup.call_count, 1)
            sec.assert_not_called()
        self.assertEqual(mb.get("ppt"), self.box)

    def test_missing_invalid_and_locked(self):
        with patch("urllib.request.urlopen") as lookup:
            for value in ("", "bad\nvalue"):
                with (
                    patch.dict(os.environ, GITHUB_TOKEN=value),
                    self.assertRaises(ValidationError),
                ):
                    auth.configure("ppt")
            with (
                patch.object(auth.sys, "platform", "darwin"),
                patch.object(
                    auth.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 44),
                ),
                self.assertRaises(ValidationError),
            ):
                exchange.private(dict(self.box, github_auth="keychain"))
            lookup.assert_not_called()
