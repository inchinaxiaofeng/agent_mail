"""Ed25519 signatures over workspace-bound envelopes. No key material in Git."""

import base64
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .team import address, check

PUBLIC = "amail:key:"
SIGNATURE = "amail:sig:"
# RFC 8410 SubjectPublicKeyInfo prefix for a 32-byte Ed25519 public key.
SPKI = bytes.fromhex("302a300506032b6570032100")


def b64(data):
    return base64.b64encode(data).decode("ascii")


def openssl(*args):
    exe = shutil.which("openssl")
    if not exe and os.name == "nt":
        git = shutil.which("git.exe")
        if git:
            candidate = Path(git).parent.parent / "mingw64" / "bin" / "openssl.exe"
            if candidate.is_file():
                exe = str(candidate)
    if exe == "/usr/bin/openssl" and os.uname().sysname == "Darwin":
        exe = next(
            (
                x
                for x in (
                    "/opt/homebrew/bin/openssl",
                    "/usr/local/opt/openssl@3/bin/openssl",
                )
                if os.path.isfile(x)
            ),
            exe,
        )
    check(exe, "OpenSSL 3+ is required for signed team mail")
    res = subprocess.run(
        [exe, *map(str, args)],
        capture_output=True,
        timeout=10,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    check(res.returncode == 0, "Team signature failed. Check identity or OpenSSL 3+.")
    return res.stdout


def _check_windows_acl(path):
    # Windows 的 st_mode 不反映 NTFS 权限。先检查存放目录，再检查密钥本身。
    script = r"""
    $ErrorActionPreference = 'Stop'
    $item = Get-Item -Force -LiteralPath $env:AMAIL_ACL_PATH
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 1 }
    $acl = Get-Acl -LiteralPath $item.FullName
    $sid = [System.Security.Principal.SecurityIdentifier]
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ($acl.GetOwner($sid).Value -ne $me) { exit 1 }
    $trusted = @($me, 'S-1-3-4', 'S-1-5-18', 'S-1-5-32-544')
    $rules = $acl.GetAccessRules($true, $true, $sid)
    if (!$rules.Count) { exit 1 }
    foreach ($rule in $rules) {
        if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin $trusted) { exit 1 }
    }
    exit 0
    """
    ps = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run(
        [str(ps), '-NoProfile', '-NonInteractive', '-Command', script],
        env=dict(os.environ, AMAIL_ACL_PATH=str(path)), capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=10, check=False,
    )
    check(result.returncode == 0, 'Unsafe Windows signing key permissions')


def account_key(owner):
    from .mailboxes import config
    from .sync import _sync_lock

    check(address("human@" + owner), "Invalid owner")
    root = config().parent / "signing"
    key = root / (owner + ".pem")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _sync_lock(root):
        if os.name == 'nt':
            _check_windows_acl(root)
        if not key.exists():
            data = openssl("genpkey", "-algorithm", "Ed25519")
            with os.fdopen(
                os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
            ) as f:
                f.write(data)
        if os.name == 'nt':
            _check_windows_acl(key)
        else:
            check(
                not key.is_symlink() and not key.stat().st_mode & 0o077,
                "Unsafe signing key permissions",
            )
        pub = openssl("pkey", "-in", key, "-pubout", "-outform", "DER")
        check(
            pub.startswith(SPKI) and len(pub) == len(SPKI) + 32,
            "Wrong signing key type",
        )
        return key, b64(pub[len(SPKI) :])


def payload(sid, m, refs):
    fields = [
        "amail-v2",
        sid,
        m.id,
        m.type,
        m.from_agent,
        m.to[0],
        m.thread_id,
        m.reply_to or "",
        m.created_at,
        m.priority,
        "1" if m.expects_reply else "0",
        m.repo,
        m.target_session or "",
        m.subject,
    ]
    check(
        all(
            isinstance(x, str) and "\n" not in x and "\r" not in x
            for x in fields + refs
        )
        and not any("," in x for x in refs),
        "Invalid signed header",
    )
    return "\n".join([*fields, m.body.rstrip("\n"), ",".join(refs)]).encode()


def sign(sid, m):
    key, pub = account_key(m.from_agent.split("@")[1])
    m.refs.append(PUBLIC + pub)
    m.body = m.body.replace("\r\n", "\n").replace("\r", "\n")
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "mail"
        data.write_bytes(payload(sid, m, m.refs))
        sig = openssl("pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", data)
    m.refs.append(SIGNATURE + b64(sig))
    return pub


def verify(sid, m):
    check(
        len(m.refs) >= 2
        and m.refs[-2].startswith(PUBLIC)
        and m.refs[-1].startswith(SIGNATURE),
        "Missing team signature",
    )
    pub = m.refs[-2][len(PUBLIC) :]
    raw = base64.b64decode(pub, validate=True)
    sig = base64.b64decode(m.refs[-1][len(SIGNATURE) :], validate=True)
    check(len(raw) == 32 and len(sig) == 64, "Invalid team key or signature")
    with tempfile.TemporaryDirectory() as tmp:
        key, data, signature = [Path(tmp) / x for x in ("pub", "mail", "sig")]
        key.write_bytes(SPKI + raw)
        data.write_bytes(payload(sid, m, m.refs[:-1]))
        signature.write_bytes(sig)
        openssl(
            "pkeyutl",
            "-verify",
            "-rawin",
            "-pubin",
            "-keyform",
            "DER",
            "-inkey",
            key,
            "-in",
            data,
            "-sigfile",
            signature,
        )
    return pub
