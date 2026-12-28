"""Ed25519 signatures over workspace-bound envelopes. No key material in Git."""

import base64
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .team import address, check
from .live_platform import private_directory, private_file

PUBLIC = "amail:key:"
SIGNATURE = "amail:sig:"
# RFC 8410 SubjectPublicKeyInfo prefix for a 32-byte Ed25519 public key.
SPKI = bytes.fromhex("302a300506032b6570032100")


def b64(data):
    return base64.b64encode(data).decode("ascii")


@lru_cache(maxsize=4)
def _windows_openssl(exe, git, program_files):
    # Prefer a supported Git for Windows installation. The normal PowerShell
    # PATH usually contains Git/cmd but neither of Git's OpenSSL directories.
    roots = [Path(program_files) / "Git"]
    if git and Path(git).is_absolute():
        folder = Path(git).parent
        if folder.name.lower() in ("bin", "cmd"):
            base = folder.parent
            roots.append(base.parent if base.name.lower() in ("mingw64", "usr") else base)
    candidates = [root / name for root in roots
                  for name in ("mingw64/bin/openssl.exe", "usr/bin/openssl.exe")]
    if exe:
        candidates.append(Path(exe))
    for path in dict.fromkeys(candidates):
        if not (path.is_absolute() and path.name.lower() == "openssl.exe" and path.is_file()):
            continue
        try:
            version = subprocess.run([str(path), "version"], stdin=subprocess.DEVNULL,
                                     capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        words = version.stdout.split()
        if not version.returncode and len(words) >= 2 and words[0] == b"OpenSSL":
            major = words[1].split(b".", 1)[0]
            if major.isdigit() and int(major) >= 3:
                return str(path)
    check(False, "Install OpenSSL 3+ or Git for Windows")


def _openssl_executable():
    exe = shutil.which("openssl")
    if os.name == "nt":
        return _windows_openssl(exe, shutil.which("git"), os.environ.get("ProgramFiles", r"C:\Program Files"))
    if exe == "/usr/bin/openssl" and sys.platform == "darwin":
        exe = next(
            (
                x
                for x in (
                    "/opt/homebrew/bin/openssl",
                    "/opt/homebrew/opt/openssl@3/bin/openssl",
                    "/usr/local/opt/openssl@3/bin/openssl",
                )
                if os.path.isfile(x)
            ),
            exe,
        )
    check(exe, "OpenSSL 3+ is required for signed team mail")
    return exe


def openssl(*args):
    # Some native OpenSSL builds cannot open Unicode argv paths. CreateProcessW
    # handles a Unicode working directory, so only pass ASCII names beneath it.
    cwd = None
    if os.name == "nt":
        cwd = next((arg.parent for arg in args if isinstance(arg, Path)), None)
        args = [arg.relative_to(cwd) if isinstance(arg, Path) and arg.is_relative_to(cwd)
                else arg for arg in args]
    res = subprocess.run(
        [_openssl_executable(), *map(str, args)], cwd=cwd, stdin=subprocess.DEVNULL,
        capture_output=True, timeout=10, check=False
    )
    check(res.returncode == 0, "Team signature failed. Check identity or OpenSSL 3+.")
    return res.stdout


def _key_path(owner):
    from .mailboxes import config

    check(address("human@" + owner), "Invalid owner")
    key = config().parent / "signing" / (owner + ".pem")
    if os.name == "nt":
        check(not os.path.isreserved(key.name) if hasattr(os.path, "isreserved")
              else not key.is_reserved(), "Invalid Windows signing filename")
    return key


def has_registered_key(owner, public):
    """Mounting a second device without its key must not create a replacement."""
    return os.path.lexists(_key_path(owner)) and account_key(owner, create=False)[1] == public


@contextmanager
def _account_key(owner, *, create=True):
    """Pin the validated file while OpenSSL derives the public key and signs."""
    from .sync import _sync_lock

    key = _key_path(owner)
    root = key.parent
    if create:
        if os.name == "nt" and sys.version_info >= (3, 13):
            # Python 3.13+ applies the private ACL for mode 0700 on Windows.
            # The desktop listener runs with site-packages disabled.
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            private_directory(root)
    else:
        check(key.is_file(), "Use the device holding the registered account key")
    with ExitStack() as stack:
        if os.name == "nt":
            from . import _winfiles

            stack.enter_context(_winfiles.private_directory(root))
        stack.enter_context(_sync_lock(root))
        if os.name == "nt":
            generate = (lambda: openssl("genpkey", "-algorithm", "Ed25519")) if create else None
            stack.enter_context(_winfiles.signing_file(key, generate))
        else:
            if create and not key.exists():
                data = openssl("genpkey", "-algorithm", "Ed25519")
                with os.fdopen(
                    os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
                ) as f:
                    f.write(data)
            check(private_file(key), "Unsafe signing key permissions")
        pub = openssl("pkey", "-in", key, "-pubout", "-outform", "DER")
        check(
            pub.startswith(SPKI) and len(pub) == len(SPKI) + 32,
            "Wrong signing key type",
        )
        yield key, b64(pub[len(SPKI) :])


def account_key(owner, *, create=True):
    with _account_key(owner, create=create) as pair:
        return pair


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


def sign_bytes(key, raw):
    with tempfile.TemporaryDirectory(dir=key.parent if os.name == "nt" else None) as tmp:
        data = Path(tmp) / "payload"
        data.write_bytes(raw)
        return openssl("pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", data)


def sign(sid, m, *, create_key=True):
    with _account_key(m.from_agent.split("@")[1], create=create_key) as (key, pub):
        m.refs.append(PUBLIC + pub)
        m.body = m.body.replace("\r\n", "\n").replace("\r", "\n")
        sig = sign_bytes(key, payload(sid, m, m.refs))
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
