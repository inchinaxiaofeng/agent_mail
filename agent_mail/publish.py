"""Team outbox timing. All mutations use the existing per-store sync lock."""

import hashlib
import json
import subprocess
import time

from . import mailboxes as mb
from .exchange import Exchange, VisibilityRateLimit, digest
from .github_auth import token_configured
from .store import AgentMailError, ValidationError
from .sync import _sync_lock

WINDOW = 10
TOKEN_WINDOW = 2
CLOCK = "outbox-window.json"


def start(store):
    # Set before first queue write. A crash leaves the signed intent recoverable.
    # Only new batches get the shorter window. Retry and existing deadlines stand.
    window = min(WINDOW, TOKEN_WINDOW) if token_configured(store.mailbox) else WINDOW
    store._atomic_write_json(
        store.tmp_dir / CLOCK, {"due": time.time() + window, "failures": 0}
    )


def _clock(tmp):
    try:
        return json.loads((tmp / CLOCK).read_text())
    except FileNotFoundError:
        return {"due": 0, "failures": 0}  # v1.6 queues are immediately eligible.


def retrying(tmp, now):
    clock = _clock(tmp)
    return clock["failures"] > 0 and clock["due"] > now


def delay(tmp, now):
    """Scheduling hint only. Always recheck after taking sync.lock."""
    if (tmp / "send-intent.json").exists():
        return 0
    try:
        if json.loads((tmp / "outbox.json").read_text()):
            return max(0, _clock(tmp)["due"] - now)
    except FileNotFoundError:
        pass
    return None


def flush_locked(ex, pending):
    """Use the original transport for all signature, visibility and lease checks."""
    tmp = ex.store.tmp_dir
    clock = _clock(tmp)
    if clock["due"] > time.time():
        anchor = json.loads(ex.anchor.read_text()) if ex.anchor.exists() else {}
        return {
            "mailbox": ex.box["alias"],
            "head": anchor.get("head"),
            "received": 0,
            "published": 0,
            "pending": len(pending),
            "unsigned": len(anchor.get("unsigned", {})),
            "retry_at": clock["due"],
        }
    try:
        result = ex.run()
    except VisibilityRateLimit:
        # Exchange maintains the server deadline, scoped to its credentials.
        raise
    except Exception:
        failures = min(clock["failures"] + 1, 9)
        pause = min(1800, WINDOW * 2 ** (failures - 1))
        ex.store._atomic_write_json(
            tmp / CLOCK, {"due": time.time() + pause, "failures": failures}
        )
        raise
    (tmp / CLOCK).unlink(missing_ok=True)
    return result


def _wait(seconds):
    if seconds > 0:
        time.sleep(seconds)


def finish(store, msg, *, before_publish=None):
    """Finish a buffered send. An optional guard runs under the reacquired
    store lock before recovering or flushing any messages in the batch."""
    if msg.get("delivery") != "buffered":
        return msg
    box = store.mailbox
    due, name, blob = (msg.pop(k) for k in ("due", "queued_file", "queued_blob"))
    try:
        ex = Exchange(box, store)
        ex._check_backoff()
        if due - time.time() > WINDOW:
            raise ValidationError("Retry scheduled. Check this ID, do not resend.")
        _wait(due - time.time())
        with _sync_lock(store.home):
            mb.require(
                mb.get(box["alias"]) == box and not box.get("observe"),
                "Mailbox changed",
            )
            if before_publish is not None:
                before_publish()
            mb.recover_intent(store)
            pending = json.loads(ex.queue.read_text())
            if msg["id"] in pending and flush_locked(ex, pending)["pending"]:
                raise ValidationError("Retry scheduled. Check this ID, do not resend.")
            # Another sender or a daemon may have finished our batch. Verify our
            # own immutable bytes against the authenticated index, not queue absence.
            anchor = json.loads(ex.anchor.read_text())
            mb.require(
                anchor.get("verified_store") == box["store_id"]
                and anchor["files"].get("messages/" + name) == blob,
                "Delivery unconfirmed. Check this ID, do not resend.",
            )
        return dict(msg, delivery="verified")
    except (
        AgentMailError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        return dict(msg, delivery="pending", error=str(exc)[:200])


def ticket(store, msg, record):
    mid, path, expected = record
    mb.require(mid == msg["id"], "Mismatched send intent")
    raw = path.read_bytes()
    mb.require(digest(raw) == expected, "Pending message changed")
    blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    return dict(
        mb.tag(store.mailbox, msg),
        delivery="buffered",
        due=_clock(store.tmp_dir)["due"],
        queued_file=path.name,
        queued_blob=blob,
    )
