"""Local GitHub metadata credentials. No credentials in mailbox files or Git arguments."""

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


def _checked(value):
    mb.require(
        isinstance(value, str) and _TOKEN.fullmatch(value),
        "Invalid GitHub token format",
    )
    return value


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
    return box.get("github_auth") == "keychain" and sys.platform == "darwin"


def token(box):
    value = _environment_token(box)
    if value:
        return _checked(value)
    mode = box.get("github_auth")
    if mode == "keychain":
        return _keychain(box)
    mb.require(mode in (None, "environment"), "Unknown GitHub authentication mode")
    return None


def configure(alias, *, keychain=False, levels=None):
    """Check the actual repository before enabling a new credential source."""
    from .exchange import private

    box = mb.get(alias)
    value = os.getenv("GITHUB_TOKEN")
    if keychain:
        mb.require(sys.platform == "darwin", "Keychain requires macOS")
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
