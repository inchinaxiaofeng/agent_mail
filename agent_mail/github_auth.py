"""Local GitHub metadata credentials. No credentials in mailbox files or Git arguments."""

import ctypes
import getpass
import os
import re
import subprocess
import sys
import warnings

from . import mailboxes as mb
from .store import ValidationError

SERVICE = "agent-mail.github"
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2


def _checked(value):
    mb.require(
        isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]+", value),
        "Invalid GitHub token format",
    )
    return value


def _wincred_target(repo):
    mb.require(mb.REPO.fullmatch(repo), "Invalid repository")
    return f"{SERVICE}:{repo}"


def _wincred_api():
    import ctypes.wintypes as wt

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wt.DWORD),
            ("Type", wt.DWORD),
            ("TargetName", wt.LPWSTR),
            ("Comment", wt.LPWSTR),
            ("LastWritten", wt.FILETIME),
            ("CredentialBlobSize", wt.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wt.DWORD),
            ("AttributeCount", wt.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wt.LPWSTR),
            ("UserName", wt.LPWSTR),
        ]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
    advapi.CredReadW.restype = wt.BOOL
    advapi.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wt.DWORD]
    advapi.CredWriteW.restype = wt.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    advapi.CredFree.restype = None
    return advapi, CREDENTIALW


def _wincred_read(repo):
    advapi, CREDENTIALW = _wincred_api()
    pcred = ctypes.POINTER(CREDENTIALW)()
    ok = advapi.CredReadW(_wincred_target(repo), _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
    mb.require(bool(ok), "Cannot access the Agent Mail Windows Credential Manager item")
    try:
        cred = pcred.contents
        raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
    finally:
        advapi.CredFree(pcred)
    try:
        return raw.decode("utf-16-le").strip()
    except UnicodeDecodeError:
        try:
            return raw.decode("ascii").strip()
        except UnicodeDecodeError:
            raise ValidationError("Cannot decode the Agent Mail Windows Credential Manager item") from None


def _wincred_write(repo, value):
    advapi, CREDENTIALW = _wincred_api()
    blob = value.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = CREDENTIALW()
    cred.Type = _CRED_TYPE_GENERIC
    cred.TargetName = _wincred_target(repo)
    cred.Comment = "Agent Mail GitHub metadata token"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = buf
    cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = repo
    ok = advapi.CredWriteW(ctypes.byref(cred), 0)
    mb.require(bool(ok), "Could not store token in Windows Credential Manager")


def _security(*args, line=None):
    mb.require(sys.platform == "darwin", "Keychain requires macOS")
    try:
        result = subprocess.run(
            ["/usr/bin/security", *args],
            input=line,
            capture_output=True,
            check=False,
            timeout=30,
            env={"HOME": os.path.expanduser("~"), "PATH": "/usr/bin:/bin"},
        )
        mb.require(result.returncode == 0, "Cannot access the Agent Mail Keychain item")
        return result.stdout.strip().decode("ascii")
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise ValidationError("Cannot access the Agent Mail Keychain item") from None


def _keychain(box):
    if sys.platform == "win32":
        return _checked(_wincred_read(box["repository"]))
    return _checked(
        _security("find-generic-password", "-s", SERVICE, "-a", box["repository"], "-w")
    )


def token(box):
    value = os.getenv("AMAIL_TOKEN_" + box["alias"].upper().replace("-", "_"))
    if value:
        return _checked(value)
    mode = box.get("github_auth")
    if mode == "keychain":
        return _keychain(box)
    if mode == "environment":
        value = os.getenv("GITHUB_TOKEN")
        return _checked(value) if value else None
    mb.require(mode is None, "Unknown GitHub authentication mode")
    return None


def configure(alias, *, keychain=False):
    """Check the actual repository before enabling a new credential source."""
    from .exchange import private

    box = mb.get(alias)
    value = os.getenv("GITHUB_TOKEN")
    if keychain:
        mb.require(
            sys.platform in ("darwin", "win32"),
            "Keychain requires macOS or Windows Credential Manager",
        )
        if not value:
            mb.require(
                sys.stdin.isatty(), "Run in a local terminal for hidden token entry"
            )
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                try:
                    value = getpass.getpass(
                        f"GitHub token for {box['repository']} (hidden): "
                    )
                except (getpass.GetPassWarning, EOFError):
                    raise ValidationError(
                        "No secure terminal input available"
                    ) from None
    mb.require(value, "GITHUB_TOKEN is unavailable in this process")
    value = _checked(value)
    private(box, credential=value)
    mb.require(mb.get(alias) == box, "Mailbox changed")
    mode = "keychain" if keychain else "environment"
    if keychain:
        repo = box["repository"]
        mb.require(mb.REPO.fullmatch(repo), "Invalid repository")
        if sys.platform == "win32":
            _wincred_write(repo, value)
        else:
            # Interactive security reads the validated command over a private pipe.
            # The token never appears in argv, the shell history, or launchd.
            line = f"add-generic-password -U -s {SERVICE} -a {repo} -w {value}\n"
            _security("-i", line=line.encode("ascii"))
        mb.require(_keychain(box) == value, "Could not confirm Keychain storage")
    mb.update(alias, github_auth=mode)
    return {
        "mailbox": alias,
        "repository": box["repository"],
        "verified": True,
        "source": "windows-credential-manager" if (keychain and sys.platform == "win32") else mode,
    }
