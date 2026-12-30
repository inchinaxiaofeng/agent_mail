"""Ed25519 signatures over workspace-bound envelopes. No key material in Git."""

import base64
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .team import address, check
from .live_platform import private_directory, private_file

try:
    from cryptography.exceptions import InvalidSignature as _InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey as _Ed25519PrivateKey,
        Ed25519PublicKey as _Ed25519PublicKey,
    )
    from cryptography.hazmat.primitives.serialization import (
        Encoding as _Encoding,
        NoEncryption as _NoEncryption,
        PrivateFormat as _PrivateFormat,
        PublicFormat as _PublicFormat,
        load_pem_private_key as _load_pem_private_key,
    )

    _HAS_CRYPTOGRAPHY = True
except ImportError:
    _HAS_CRYPTOGRAPHY = False

PUBLIC = "amail:key:"
SIGNATURE = "amail:sig:"
# RFC 8410 SubjectPublicKeyInfo prefix for a 32-byte Ed25519 public key.
SPKI = bytes.fromhex("302a300506032b6570032100")
_KEY_CACHE = {}


def b64(data):
    return base64.b64encode(data).decode("ascii")


def openssl(*args):
    exe = shutil.which("openssl")
    if exe == "/usr/bin/openssl" and os.uname().sysname == "Darwin":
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
    # Some native OpenSSL builds cannot open Unicode argv paths. CreateProcessW
    # handles a Unicode working directory, so only pass ASCII names beneath it.
    cwd = None
    if os.name == "nt":
        cwd = next((arg.parent for arg in args if isinstance(arg, Path)), None)
        args = [arg.relative_to(cwd) if isinstance(arg, Path) else arg for arg in args]
    res = subprocess.run(
        [exe, *map(str, args)], cwd=cwd, capture_output=True, timeout=10, check=False
    )
    check(res.returncode == 0, "Team signature failed. Check identity or OpenSSL 3+.")
    return res.stdout


def _key_path(owner):
    from .mailboxes import config

    check(address("human@" + owner), "Invalid owner")
    return config().parent / "signing" / (owner + ".pem")


def has_registered_key(owner, public):
    """A second device can observe without provisioning a new identity."""
    return os.path.lexists(_key_path(owner)) and account_key(owner, create=False)[1] == public


def _load_ed25519_private(key):
    st = os.stat(key)
    cache_key = (str(key), st.st_mtime_ns, st.st_size)
    priv = _KEY_CACHE.get(cache_key)
    if priv is not None:
        return priv
    try:
        priv = _load_pem_private_key(Path(key).read_bytes(), password=None)
    except Exception:
        check(False, "Team signature failed. Check identity or OpenSSL 3+.")
    check(isinstance(priv, _Ed25519PrivateKey), "Wrong signing key type")
    if len(_KEY_CACHE) >= 64:
        _KEY_CACHE.clear()
    _KEY_CACHE[cache_key] = priv
    return priv


def account_key(owner, *, create=True):
    from .sync import _sync_lock

    key = _key_path(owner)
    root = key.parent
    if not create:
        check(key.is_file(), "Use the device holding the registered account key")
    private_directory(root)
    with _sync_lock(root):
        if create and not key.exists():
            if _HAS_CRYPTOGRAPHY:
                priv = _Ed25519PrivateKey.generate()
                data = priv.private_bytes(
                    _Encoding.PEM, _PrivateFormat.PKCS8, _NoEncryption()
                )
            else:
                data = openssl("genpkey", "-algorithm", "Ed25519")
            with os.fdopen(
                os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
            ) as f:
                f.write(data)
        check(
            private_file(key),
            "Unsafe signing key permissions",
        )
        if _HAS_CRYPTOGRAPHY:
            priv = _load_ed25519_private(key)
            raw_pub = priv.public_key().public_bytes(_Encoding.Raw, _PublicFormat.Raw)
            return key, b64(raw_pub)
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


def sign_bytes(key, raw):
    if _HAS_CRYPTOGRAPHY:
        return _load_ed25519_private(key).sign(raw)
    with tempfile.TemporaryDirectory(dir=key.parent if os.name == "nt" else None) as tmp:
        data = Path(tmp) / "payload"
        data.write_bytes(raw)
        return openssl("pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", data)


def sign(sid, m, *, create_key=True):
    key, pub = account_key(m.from_agent.split("@")[1], create=create_key)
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
    msg_bytes = payload(sid, m, m.refs[:-1])
    if _HAS_CRYPTOGRAPHY:
        try:
            _Ed25519PublicKey.from_public_bytes(raw).verify(sig, msg_bytes)
        except (_InvalidSignature, ValueError):
            check(False, "Team signature failed. Check identity or OpenSSL 3+.")
        return pub
    with tempfile.TemporaryDirectory() as tmp:
        key, data, signature = [Path(tmp) / x for x in ("pub", "mail", "sig")]
        key.write_bytes(SPKI + raw)
        data.write_bytes(msg_bytes)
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
