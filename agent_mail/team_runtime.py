"""Single long-running team sync owner per user, independent of model processes."""

import errno
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import mailboxes as mb
from .live_platform import private_directory


def _dir():
    return mb.config().parent / "team-runtime"


def _lock(stream):
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise
        return False
    return True


def owner():
    """An old marker on disk alone is never evidence of a running process."""
    root = _dir()
    try:
        with (root / "owner.lock").open("r+b") as stream:
            if _lock(stream):
                return {}
            return json.loads((root / "owner.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def running():
    return owner().get("auto", False)


def stop():
    """Cooperative stop only. Never signal an arbitrary PID or interrupt a turn."""
    state = owner()
    if state.get("auto"):
        # Publish complete bytes and a directory event even when a stale
        # marker exists. A truncate/write can wake kqueue before the write.
        root = _dir()
        f = tempfile.NamedTemporaryFile(dir=root, prefix="stop-", delete=False)
        try:
            with f:
                f.write(state["instance"].encode("ascii"))
            os.replace(f.name, root / "stop")
        finally:
            Path(f.name).unlink(missing_ok=True)


@contextmanager
def lease(auto, aliases):
    root = _dir()
    private_directory(root)
    if (root / "owner.lock").is_symlink():
        raise mb.ValidationError("Unsafe team lock")
    with (root / "owner.lock").open("a+b") as stream:
        mb.require(_lock(stream), "Team sync already running. Check amail team service status")
        instance = os.urandom(16).hex()
        state = dict(instance=instance, auto=auto, only=list(aliases), started=int(time.time()))
        tmp = root / ("owner-" + instance)
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, root / "owner.json")

        def stopping():
            if not auto:
                return False
            try:
                return (root / "stop").read_text(encoding="ascii") == instance
            except FileNotFoundError:
                return False

        try:
            yield stopping
        finally:
            (root / "owner.json").unlink(missing_ok=True)


def describe(box, state):
    """Local health only. Do not expose session IDs, credentials or mail content."""
    from .team_desktop import ROUTER_KEYS

    alias = box["alias"]
    selected = bool(state and (not state["only"] or alias in state["only"]))
    root = mb.location(box["store_id"]) / "tmp"
    # Keep the original Codex-only field for older Web and Float clients.
    routers = {
        agent: box[key]["identity"]
        for agent, key in ROUTER_KEYS.items()
        if not box.get("observe") and (box.get(key) or {}).get("identity")
    }
    result = dict(watching=bool(selected and box.get("enabled") and box.get("autosync")),
                  desktop=routers.get("codex"), routers=routers)
    for filename, key in (("last-sync.json", "last_sync"), ("last-route.json", "last_route")):
        try:
            record = json.loads((root / filename).read_text(encoding="utf-8"))
            result[key] = int(record["checked_at"])
        except (OSError, ValueError, KeyError, TypeError):
            result[key] = None
    return result


def service(action):
    if os.name == "nt":
        from . import team_service as manager
    else:
        from . import posix_service as manager
    if action == "install":
        mb.require(not owner() or running(), "Stop the manual team daemon before installing")
        result = manager.install()
    elif action == "uninstall":
        result = manager.uninstall()
    else:
        result = manager.status()
    if action != "uninstall":
        state = owner()
        if result.get("legacy") and result.get("running"):
            state = {"only": []}
        result["mailboxes"] = {
            alias: describe(box, state) for alias, box in mb.entries().items() if mb.team(box)
        }
    return result
