"""Unit tests for Windows Credential Manager backend in agent_mail.github_auth."""

import ctypes
import io
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_mail import exchange
from agent_mail import github_auth as auth
from agent_mail import mailboxes as mb
from agent_mail.store import ValidationError


def _repo_metadata(repo="org/ppt", repo_id=42):
    payload = (
        f'{{"id":{repo_id},"full_name":"{repo}","visibility":"private","default_branch":"main"}}'
    ).encode("utf-8")
    return io.BytesIO(payload)


class FakeAdvapi32:
    """In-memory mock of Windows advapi32 Cred*W APIs for cross-platform testing."""

    def __init__(self):
        self.store = {}  # target_name -> (cred_type, persist, username, blob_bytes)
        self.last_error = 0
        self.allocated = {}  # ptr_addr -> (cred_struct, blob_buf)
        self.freed_count = 0
        self.read_calls = []
        self.write_calls = []
        self.delete_calls = []
        self.fail_read_error = None
        self.fail_write = False
        self.fail_delete_error = None

    def CredWriteW(self, cred_ptr, flags):
        cred = cred_ptr._obj
        self.write_calls.append(
            {
                "target": cred.TargetName,
                "type": cred.Type,
                "persist": cred.Persist,
                "username": cred.UserName,
                "size": cred.CredentialBlobSize,
                "flags": flags,
            }
        )
        if self.fail_write:
            self.last_error = 5  # ERROR_ACCESS_DENIED
            return 0
        blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        self.store[cred.TargetName] = (cred.Type, cred.Persist, cred.UserName, blob)
        self.last_error = 0
        return 1

    def CredReadW(self, target, cred_type, flags, out_ptr):
        self.read_calls.append({"target": target, "type": cred_type, "flags": flags})
        if self.fail_read_error is not None:
            self.last_error = self.fail_read_error
            return 0
        entry = self.store.get(target)
        if not entry or entry[0] != cred_type:
            self.last_error = auth._ERROR_NOT_FOUND
            return 0
        stored_type, persist, username, blob = entry
        buf = ctypes.create_string_buffer(blob, len(blob))
        cred = auth._CREDENTIALW(
            Flags=0,
            Type=stored_type,
            TargetName=target,
            Comment=None,
            LastWritten=auth._FILETIME(0, 0),
            CredentialBlobSize=len(blob),
            CredentialBlob=ctypes.addressof(buf),
            Persist=persist,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName=username,
        )
        ptr = ctypes.pointer(cred)
        self.allocated[ctypes.addressof(cred)] = (cred, buf, ptr)
        out_ptr._obj.value = ctypes.cast(ptr, ctypes.c_void_p).value
        # Assign pointer contents into the caller's _PCREDENTIALW
        ctypes.memmove(ctypes.addressof(out_ptr._obj), ctypes.byref(ptr), ctypes.sizeof(ptr))
        self.last_error = 0
        return 1

    def CredDeleteW(self, target, cred_type, flags):
        self.delete_calls.append({"target": target, "type": cred_type, "flags": flags})
        if self.fail_delete_error is not None:
            self.last_error = self.fail_delete_error
            return 0
        entry = self.store.get(target)
        if not entry or entry[0] != cred_type:
            self.last_error = auth._ERROR_NOT_FOUND
            return 0
        del self.store[target]
        self.last_error = 0
        return 1

    def CredFree(self, ptr):
        self.freed_count += 1
        addr = ctypes.cast(ptr, ctypes.c_void_p).value
        self.allocated.pop(addr, None)


class WindowsCredentialsTest(unittest.TestCase):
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
        self.dll = FakeAdvapi32()

    def _win_patches(self):
        return (
            patch.object(auth.sys, "platform", "win32"),
            patch.object(auth, "_advapi32", return_value=self.dll),
            patch.object(auth, "_win_last_error", side_effect=lambda: self.dll.last_error),
        )

    def test_set_get_delete_and_per_repo_isolation(self):
        p1, p2, p3 = self._win_patches()
        with p1, p2, p3:
            auth.set_token("org/ppt", "tok_ppt_1")
            auth.set_token("org/other", "tok_other_2")

            self.assertEqual(auth.get_token("org/ppt"), "tok_ppt_1")
            self.assertEqual(auth.get_token("org/other"), "tok_other_2")
            self.assertEqual(
                set(self.dll.store.keys()),
                {f"{auth.SERVICE}:org/ppt", f"{auth.SERVICE}:org/other"},
            )
            for call in self.dll.write_calls:
                self.assertEqual(call["type"], auth.CRED_TYPE_GENERIC)
                self.assertEqual(call["persist"], auth.CRED_PERSIST_LOCAL_MACHINE)

            # Every successful CredReadW must release its native buffer via CredFree.
            self.assertEqual(len(self.dll.allocated), 0)
            self.assertGreaterEqual(self.dll.freed_count, 4)

            # Deleting one mailbox's credential does not affect another mailbox.
            self.assertTrue(auth.delete_token("org/ppt"))
            self.assertIsNone(auth.get_token("org/ppt"))
            self.assertEqual(auth.get_token("org/other"), "tok_other_2")
            self.assertFalse(auth.delete_token("org/ppt"))

    def test_missing_and_error_handling(self):
        p1, p2, p3 = self._win_patches()
        with p1, p2, p3:
            self.assertIsNone(auth.get_token("org/ppt"))
            with patch.dict(os.environ, GITHUB_TOKEN=""):
                with self.assertRaisesRegex(ValidationError, "Windows Credential Manager"):
                    auth.token(dict(self.box, github_auth="keychain"))

            self.dll.fail_read_error = 5
            with self.assertRaisesRegex(ValidationError, "Windows Credential Manager"):
                auth.get_token("org/ppt")
            self.dll.fail_read_error = None

            self.dll.fail_write = True
            with self.assertRaisesRegex(ValidationError, "Windows Credential Manager"):
                auth.set_token("org/ppt", "tok_fail")
            self.dll.fail_write = False

            self.dll.fail_delete_error = 5
            with self.assertRaisesRegex(ValidationError, "Windows Credential Manager"):
                auth.delete_token("org/ppt")

    def test_configure_and_token_configured_on_win32(self):
        p1, p2, p3 = self._win_patches()
        with p1, p2, p3, patch("urllib.request.urlopen", return_value=_repo_metadata()):
            result = auth.configure("ppt", keychain=True)
            self.assertTrue(result["verified"])
            self.assertEqual(result["source"], "keychain")
            self.assertNotIn("fixture_pat", mb.config().read_text())

            with patch.dict(os.environ, GITHUB_TOKEN=""):
                self.assertTrue(auth.token_configured(mb.get("ppt")))
                self.assertFalse(auth.token_configured(mb.get("other")))
                self.assertEqual(exchange._token(mb.get("ppt")), "fixture_pat")
                self.assertIsNone(exchange._token(mb.get("other")))

    def test_macos_keychain_path_untouched(self):
        ok = subprocess.CompletedProcess([], 0, b"", b"")
        read = subprocess.CompletedProcess([], 0, b"mac_tok", b"")
        with (
            patch.object(auth.sys, "platform", "darwin"),
            patch.object(auth, "_advapi32", side_effect=AssertionError("must not call advapi32 on macOS")),
            patch.object(auth.subprocess, "run", side_effect=[ok, read, read, ok]) as security,
        ):
            auth.set_token("org/ppt", "mac_tok")
            self.assertEqual(auth.get_token("org/ppt"), "mac_tok")
            self.assertTrue(auth.delete_token("org/ppt"))
            self.assertEqual(security.call_count, 4)
            self.assertTrue(auth.token_configured(dict(self.box, github_auth="keychain")))

    def test_linux_platform_rejected(self):
        with patch.object(auth.sys, "platform", "linux"):
            with patch.dict(os.environ, GITHUB_TOKEN=""):
                self.assertFalse(auth.token_configured(dict(self.box, github_auth="keychain")))
            for fn, args in (
                (auth.get_token, ("org/ppt",)),
                (auth.set_token, ("org/ppt", "tok")),
                (auth.delete_token, ("org/ppt",)),
            ):
                with self.assertRaises(ValidationError):
                    fn(*args)


if __name__ == "__main__":
    unittest.main()
