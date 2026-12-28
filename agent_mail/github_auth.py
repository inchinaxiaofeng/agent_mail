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
_TOKEN = re.compile(r"[A-Za-z0-9_]+")

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", ctypes.c_uint32),
        ("Type", ctypes.c_uint32),
        ("TargetName", ctypes.c_wchar_p),
        ("Comment", ctypes.c_wchar_p),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", ctypes.c_uint32),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", ctypes.c_uint32),
        ("AttributeCount", ctypes.c_uint32),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", ctypes.c_wchar_p),
        ("UserName", ctypes.c_wchar_p),
    ]


_PCREDENTIALW = ctypes.POINTER(_CREDENTIALW)


def _checked(value):
    mb.require(
        isinstance(value, str) and _TOKEN.fullmatch(value),
        "Invalid GitHub token format",
    )
    return value


def _win_target(repository):
    mb.require(
        isinstance(repository, str) and mb.REPO.fullmatch(repository),
        "Invalid repository",
    )
    return f"{SERVICE}:{repository}"


def _advapi32():
    mb.require(sys.platform == "win32", "Windows Credential Manager requires Windows")
    dll = ctypes.WinDLL("advapi32", use_last_error=True)
    dll.CredReadW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_PCREDENTIALW),
    ]
    dll.CredReadW.restype = ctypes.c_int
    dll.CredWriteW.argtypes = [_PCREDENTIALW, ctypes.c_uint32]
    dll.CredWriteW.restype = ctypes.c_int
    dll.CredDeleteW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
    dll.CredDeleteW.restype = ctypes.c_int
    dll.CredFree.argtypes = [ctypes.c_void_p]
    dll.CredFree.restype = None
    return dll


def _win_last_error():
    return ctypes.get_last_error()


def _win_get_token(repository):
    target = _win_target(repository)
    dll = _advapi32()
    cred_ptr = _PCREDENTIALW()
    ok = dll.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr))
    if not ok:
        if _win_last_error() == _ERROR_NOT_FOUND:
            return None
        raise ValidationError("Cannot access the Agent Mail Windows Credential Manager item")
    try:
        cred = cred_ptr.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            return None
        raw = ctypes.string_at(cred.CredentialBlob, size)
        try:
            value = raw.decode("utf-16-le")
        except UnicodeDecodeError:
            raise ValidationError("Cannot decode the Agent Mail Windows Credential Manager item") from None
        return _checked(value)
    finally:
        if cred_ptr:
            dll.CredFree(cred_ptr)


def _win_set_token(repository, value):
    target = _win_target(repository)
    value = _checked(value)
    dll = _advapi32()
    blob = value.encode("utf-16-le")
    buf = ctypes.create_string_buffer(blob, len(blob))
    cred = _CREDENTIALW(
        Flags=0,
        Type=CRED_TYPE_GENERIC,
        TargetName=target,
        Comment=None,
        LastWritten=_FILETIME(0, 0),
        CredentialBlobSize=len(blob),
        CredentialBlob=ctypes.addressof(buf),
        Persist=CRED_PERSIST_LOCAL_MACHINE,
        AttributeCount=0,
        Attributes=None,
        TargetAlias=None,
        UserName=repository,
    )
    ok = dll.CredWriteW(ctypes.byref(cred), 0)
    mb.require(bool(ok), "Cannot store the Agent Mail Windows Credential Manager item")


def _win_delete_token(repository):
    target = _win_target(repository)
    dll = _advapi32()
    ok = dll.CredDeleteW(target, CRED_TYPE_GENERIC, 0)
    if not ok:
        if _win_last_error() == _ERROR_NOT_FOUND:
            return False
        raise ValidationError("Cannot delete the Agent Mail Windows Credential Manager item")
    return True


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
    return _checked(
        _security("find-generic-password", "-s", SERVICE, "-a", box["repository"], "-w")
    )


def get_token(repository):
    mb.require(
        isinstance(repository, str) and mb.REPO.fullmatch(repository),
        "Invalid repository",
    )
    if sys.platform == "darwin":
        return _checked(
            _security("find-generic-password", "-s", SERVICE, "-a", repository, "-w")
        )
    if sys.platform == "win32":
        return _win_get_token(repository)
    raise ValidationError("Keychain requires macOS or Windows")


def set_token(repository, value):
    mb.require(
        isinstance(repository, str) and mb.REPO.fullmatch(repository),
        "Invalid repository",
    )
    value = _checked(value)
    if sys.platform == "darwin":
        # Interactive security reads the validated command over a private pipe.
        # The token never appears in argv, the shell history, or launchd.
        line = f"add-generic-password -U -s {SERVICE} -a {repository} -w {value}\n"
        _security("-i", line=line.encode("ascii"))
        mb.require(get_token(repository) == value, "Could not confirm Keychain storage")
        return
    if sys.platform == "win32":
        _win_set_token(repository, value)
        mb.require(
            _win_get_token(repository) == value,
            "Could not confirm Windows Credential Manager storage",
        )
        return
    raise ValidationError("Keychain requires macOS or Windows")


def delete_token(repository):
    mb.require(
        isinstance(repository, str) and mb.REPO.fullmatch(repository),
        "Invalid repository",
    )
    if sys.platform == "darwin":
        _security("delete-generic-password", "-s", SERVICE, "-a", repository)
        return True
    if sys.platform == "win32":
        return _win_delete_token(repository)
    raise ValidationError("Keychain requires macOS or Windows")


def _environment_token(box):
    value = os.getenv("AMAIL_TOKEN_" + box["alias"].upper().replace("-", "_"))
    if not value and box.get("github_auth") == "environment":
        value = os.getenv("GITHUB_TOKEN")
    return value


def token_configured(box):
    """Scheduling hint only. Never open Keychain under the queue lock or on each tick."""
    value = _environment_token(box)
    if value:
        return bool(_TOKEN.fullmatch(value))
    return box.get("github_auth") == "keychain" and sys.platform in ("darwin", "win32")


def token(box):
    value = _environment_token(box)
    if value:
        return _checked(value)
    mode = box.get("github_auth")
    if mode == "keychain":
        if sys.platform == "win32":
            val = _win_get_token(box["repository"])
            mb.require(
                val is not None,
                "Cannot access the Agent Mail Windows Credential Manager item",
            )
            return val
        return _keychain(box)
    mb.require(mode in (None, "environment"), "Unknown GitHub authentication mode")
    return None


def configure(alias, *, keychain=False, levels=None):
    """Check the actual repository before enabling a new credential source."""
    from .exchange import private

    box = mb.get(alias)
    value = os.getenv("GITHUB_TOKEN")
    if keychain:
        mb.require(
            sys.platform in ("darwin", "win32"),
            "Keychain requires macOS or Windows",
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
    fields = {}
    if levels is None:
        private(box, credential=value)
    else:
        from .hub_access import access, ready

        mb.require(not os.getenv("AMAIL_TOKEN_" + alias.upper().replace("-", "_")),
                   "当前邮箱有独立环境变量覆盖，请先核对凭据来源")
        mb.require(os.getenv("AMAIL_HUB_REPO", "").casefold() != box["repository"].casefold(),
                   "本仓使用专用 Hub 凭据，请先核对授权来源")
        report = access(box, levels=levels, candidate=value)
        mb.require(ready(report), report.get("hint", "仓库未启用所选功能，凭据未保存"))
        fields["hub_levels"] = levels
    mb.require(mb.get(alias) == box, "Mailbox changed")
    mode = "keychain" if keychain else "environment"
    if keychain:
        repo = box["repository"]
        mb.require(mb.REPO.fullmatch(repo), "Invalid repository")
        if sys.platform == "win32":
            set_token(repo, value)
        else:
            # Interactive security reads the validated command over a private pipe.
            # The token never appears in argv, the shell history, or launchd.
            line = f"add-generic-password -U -s {SERVICE} -a {repo} -w {value}\n"
            _security("-i", line=line.encode("ascii"))
            mb.require(_keychain(box) == value, "Could not confirm Keychain storage")
    mb.update(alias, expected=box, github_auth=mode, **fields)
    return {
        "mailbox": alias,
        "repository": box["repository"],
        "verified": True,
        **({"hub_levels": levels, "write": "not_tested"} if levels else {}),
        "source": mode,
    }
