"""Team outbox timing. All mutations use the existing per-store sync lock."""

from copy import deepcopy
import hashlib
import json
import subprocess
import time

from . import mailboxes as mb
from .exchange import Exchange, VisibilityRateLimit, digest
from .frontmatter import dump_frontmatter
from .github_auth import token_configured
from .store import AgentMailError, ValidationError
from .sync import _sync_lock

WINDOW = 10
TOKEN_WINDOW = 2
CLOCK = "outbox-window.json"


def _window(store):
    from .transport import transport_kind

    if transport_kind(store.mailbox) == "http-sqlite":
        return 0
    return min(WINDOW, TOKEN_WINDOW) if token_configured(store.mailbox) else WINDOW


def start(store, *, ready=False):
    # Set before first queue write. A crash leaves the signed intent recoverable.
    # Only new batches get the shorter window. Retry and existing deadlines stand.
    window = 0 if ready else _window(store)
    store._atomic_write_json(
        store.tmp_dir / CLOCK, {"due": time.time() + window, "failures": 0}
    )


def _clock(tmp):
    from .platform_compat import read_json_safe
    data = read_json_safe(tmp / CLOCK, default=None)
    if not isinstance(data, dict):
        return {"due": 0, "failures": 0}  # v1.6 queues are immediately eligible.
    try:
        return {"due": float(data.get("due", 0)), "failures": int(data.get("failures", 0))}
    except (TypeError, ValueError):
        return {"due": 0, "failures": 0}


def retrying(tmp, now):
    clock = _clock(tmp)
    return clock["failures"] > 0 and clock["due"] > now


def delay(tmp, now):
    """Scheduling hint only. Always recheck after taking sync.lock."""
    if (tmp / "send-intent.json").exists():
        return 0
    from .platform_compat import read_json_safe
    if read_json_safe(tmp / "outbox.json", default={}):
        return max(0, _clock(tmp)["due"] - now)
    return None


def flush_locked(ex, pending):
    """Use the original transport for all signature, visibility and lease checks."""
    from .platform_compat import read_json_strict
    from .store import ValidationError
    tmp = ex.store.tmp_dir
    clock = _clock(tmp)
    if clock["due"] > time.time():
        anchor = (
            read_json_strict(ex.anchor, error_cls=ValidationError, label="verified.json")
            if ex.anchor.exists()
            else {}
        )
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


def _blob(raw, box=None):
    from .transport import content_digest, transport_kind

    scheme = "sha256" if transport_kind(box) == "http-sqlite" else "git-sha1"
    return content_digest(raw, scheme=scheme)


class Draft(dict):
    """A one-shot, in-memory team ticket. Never recoverable by a different writer."""

    def __init__(self, store, message, ack):
        candidate = deepcopy(message)
        mb.validate_outgoing(store, candidate)
        raw = dump_frontmatter(candidate.to_frontmatter(), candidate.body).encode()
        self.store = store
        now = time.time()
        remaining = delay(store.tmp_dir, now)
        self.due = now + (_window(store) if remaining is None else min(remaining, WINDOW))
        self.expected = _blob(raw, store.mailbox)
        self._requests = iter(((message, ack),))
        super().__init__(mb.tag(store.mailbox, candidate.to_dict()), delivery="buffered",
                         due=self.due, queued_file=store._message_path(candidate).name,
                         queued_blob=self.expected)

    # A copied handle shares the same approval. Never persist a resumable draft.
    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce_ex__(self, protocol):
        raise TypeError("Send tickets cannot be serialized")


def _approve(store, draft, guard):
    # Wait without holding sync.lock. Until approval there is no immutable message,
    # ACK, send intent or queue entry for another sender or the daemon to publish.
    mb.require(draft.store is store, "Wrong store for send ticket")
    request = next(draft._requests, None)
    mb.require(request is not None, "Send ticket already used")
    msg, ack = request
    due = draft.due
    while True:
        _wait(due - time.time())
        with _sync_lock(store.home):
            try:
                mb.recover_intent(store)
                # A different sender may have opened a later batch while we waited.
                # Join it *before* the final check. Never sleep with a saved reply.
                now = time.time()
                remaining = delay(store.tmp_dir, now)
                if remaining:
                    # Do not keep a live answer waiting across retries or an
                    # unbounded sequence of new batches. Return it for review.
                    mb.require(now + remaining <= draft.due + WINDOW, "Batch deferred")
                    due = now + remaining
                    continue
                mb.validate_outgoing(store, msg)
                raw = dump_frontmatter(msg.to_frontmatter(), msg.body).encode()
                mb.require(_blob(raw, store.mailbox) == draft.expected, "Delivery scope changed")
                if guard is not None:
                    decision = guard()
                    mb.require(decision is None or decision is True, "Delivery not approved")
            except Exception:
                # A callback error is a refusal, never a retryable transport failure.
                # Do not copy exception text (possibly private) to the public receipt.
                return dict(mb.tag(store.mailbox, msg.to_dict()), delivery="rejected",
                            error="Delivery not approved")
            saved = store._save_message(msg, ack)
            return store._deliver_saved(saved, ready=True)


def finish(store, msg, *, before_publish=None):
    """Approve a staged send once, or verify delivery of an already authorized send."""
    staged = isinstance(msg, Draft)
    if staged:
        msg = _approve(store, msg, before_publish)
    elif before_publish is not None:
        raise ValidationError("A publish check needs a staged team send")
    if msg.get("delivery") != "buffered":
        return msg
    box = store.mailbox
    due, name, blob = (msg.pop(k) for k in ("due", "queued_file", "queued_blob"))
    try:
        ex = Exchange(box, store)
        ex._check_backoff()
        if due - time.time() > WINDOW:
            raise ValidationError("Retry scheduled. Check this ID, do not resend.")
        if not staged:
            _wait(due - time.time())
        with _sync_lock(store.home):
            mb.require(
                mb.get(box["alias"]) == box and not box.get("observe"),
                "Mailbox changed",
            )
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
    blob = _blob(raw, store.mailbox)
    return dict(
        mb.tag(store.mailbox, msg),
        delivery="buffered",
        due=_clock(store.tmp_dir)["due"],
        queued_file=path.name,
        queued_blob=blob,
    )
