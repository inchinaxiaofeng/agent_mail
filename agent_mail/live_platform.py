"""Process-scoped helpers for signed team mail. Never change global CLI settings."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from .store import ValidationError


def runtime_env():
    """Windows requires SystemRoot and a usable user profile even with a minimal env."""
    if os.name != "nt":
        return {}
    allow = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
             "LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"}
    return {k: v for k, v in os.environ.items() if k.upper() in allow}


def _windows_private(path):
    # POSIX permission bits on NTFS do not describe other users' access.
    import pywintypes
    import win32api
    import win32security as security

    try:
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        desc = security.GetFileSecurity(
            str(path), security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION
        )
        with_token = security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
        try:
            me = security.GetTokenInformation(with_token, security.TokenUser)[0]
        finally:
            with_token.Close()
        sid = security.ConvertSidToStringSid
        allowed = {sid(me), "S-1-5-18", "S-1-5-32-544"}  # self, SYSTEM, local administrators
        acl = desc.GetSecurityDescriptorDacl()
        if acl is None or sid(desc.GetSecurityDescriptorOwner()) not in allowed:
            return False
        for i in range(acl.GetAceCount()):
            ace = acl.GetAce(i)
            if ace[0][0] == security.ACCESS_DENIED_ACE_TYPE:
                continue
            if ace[0][0] != security.ACCESS_ALLOWED_ACE_TYPE or sid(ace[2]) not in allowed:
                return False
        return True
    except (OSError, pywintypes.error, ValueError):
        return False


def private_file(path):
    if path.is_symlink() or not path.is_file():
        return False
    if os.name == "nt":
        return _windows_private(path)
    info = path.stat()
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def check_windows_parent(path):
    if os.name == "nt" and not _windows_private(path.parent):
        raise ValidationError("Use a private NTFS user directory for Agent Mail")


def ensure_private_file(path, *, touch=False):
    check_windows_parent(path)
    if path.is_symlink() or (os.name == "nt" and path.exists() and not private_file(path)):
        raise ValidationError("Unsafe local file permissions")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not os.path.samestat(st, path.stat()) or not private_file(path):
            raise ValidationError("Unsafe local file permissions")
        if touch:
            os.utime(fd if os.utime in os.supports_fd else path, None)
    finally:
        os.close(fd)


def _bwrap(config, temp):
    """Probe the exact mount before passing a prompt. Disabled user namespaces are common."""
    binary = "/usr/bin/bwrap"
    if not os.access(binary, os.X_OK) or not temp:
        return []
    blank = Path(temp) / "no-mcp.json"
    blank.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    args = [binary, "--die-with-parent", "--dev-bind", "/", "/", "--ro-bind",
            str(blank), str(config), "--"]
    try:
        probe = subprocess.run([*args, "/bin/true"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=3, check=False, env={"PATH": os.defpath})
        return args if probe.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        return []


def agy_command(cli, temp=None):
    """Choose a supported local overlay once. Never retry a model invocation."""
    if os.name == "nt" and Path(cli).suffix.lower() in {".cmd", ".bat"}:
        raise ValidationError("Use the native agy.exe for Live")
    config = Path.home() / ".gemini" / "config" / "mcp_config.json"
    if not config.is_file():
        return [cli]
    config = config.resolve()
    if sys.platform == "linux":
        return [*_bwrap(config, temp), cli]
    sandbox = "/usr/bin/sandbox-exec"
    if sys.platform == "darwin" and os.access(sandbox, os.X_OK):
        return [
            sandbox, "-D", "MCP=" + str(config), "-p",
            '(version 1)(allow default)(deny file-read-data file-write* (literal (param "MCP")))',
            cli,
        ]
    return [cli]
