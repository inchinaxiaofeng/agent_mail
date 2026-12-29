"""Workspace membership, local role management and unattended Git transport."""

import concurrent.futures
import json
import os
import re
import select
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

from . import mailboxes as mb
from . import publish, team
from .exchange import Exchange, VisibilityRateLimit
from .github_auth import token_configured
from .sync import _sync_lock


def github_user():
    auth = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-T",
            "git@github.com",
        ],
        capture_output=True,
        check=False,  # GitHub SSH returns non-zero for its successful greeting.
        timeout=20,
        text=True,
    )
    match = re.search(
        r"Hi ([a-zA-Z0-9-]+)! You've successfully authenticated",
        auth.stdout + auth.stderr,
    )
    mb.require(match, "Could not verify GitHub SSH identity")
    return match[1].lower()


def discover(repository):
    """Read an existing team manifest into a throwaway bare cache. Never publish."""
    mb.require(isinstance(repository, str), "Expected a GitHub repository")
    name = re.sub(r"^(https://github\.com/|git@github\.com:)", "", repository.strip())
    name = re.sub(r"(?:\.git)?/?$", "", name)
    mb.require(mb.REPO.fullmatch(name), "Expected owner/repo or a GitHub URL")
    username = github_user()
    with tempfile.TemporaryDirectory() as tmp:
        ex = Exchange({"repository": name}, SimpleNamespace(tmp_dir=Path(tmp)))
        ex.cache.mkdir()
        ex.git("init", "--bare")
        ex.git("fetch", "--no-tags", "--depth=1", ex.url, "refs/heads/main")
        size = ex.git("cat-file", "-s", "FETCH_HEAD:.agent_mail.json")
        mb.require(int(size) < 16384, "Oversize mailbox manifest")
        manifest = json.loads(ex.git("cat-file", "blob", "FETCH_HEAD:.agent_mail.json"))
    mb.require(
        isinstance(manifest, dict)
        and manifest.get("external") is True
        and manifest.get("addressing") in team.MODES
        and str(manifest.get("repository_id", "")).isdigit()
        and mb.ID.fullmatch(str(manifest.get("store_id", ""))),
        "Not a team repository",
    )
    return {
        "username": username,
        "repository": name,
        "repository_id": str(manifest["repository_id"]),
        "store_id": manifest["store_id"],
    }


def mount(
    alias,
    repository,
    repository_id,
    username,
    store_id=None,
    *,
    create=False,
    agents=(),
    local=(),
    resume=False,
    observe=False,
):
    username = username.lower()
    mb.require(
        team.address("human@" + username) and username == github_user(),
        "GitHub identity mismatch",
    )
    mb.require(
        bool(create) != bool(store_id),
        "Specify an existing store ID or create a fresh mailbox",
    )
    mb.require(not (observe and create), "Read-only clients cannot create workspaces")
    me = "human@" + username
    roster = team.profile(username, [{"name": "human", "type": "human"}, *agents])
    peers = [
        a["name"] + "@" + username for a in roster["agents"] if a["name"] != "human"
    ]
    enabled = [name + "@" + username for name in local]
    mb.validate_members(me, peers, enabled if create else [])
    mb.require(
        len(enabled) == len(set(enabled))
        and all(team.address(name) for name in enabled),
        "Invalid local agent",
    )
    old = None
    if resume:
        # Resume an interrupted bootstrap or renamed repository, never a different mailbox.
        home = mb.location(store_id)
        meta = json.loads((home / ".agent_mail.json").read_text())
        mb.require(
            meta.get("external") is True
            and meta["store_id"] == store_id
            and meta["repository_id"] == str(repository_id)
            and meta.get("addressing") in team.MODES
            and not list((home / "messages").iterdir()),
            "Not an empty pending team registration",
        )
        with _sync_lock(mb.config().parent):
            boxes = mb.entries()
            mb.require(
                alias not in boxes
                and mb.NAME.fullmatch(alias)
                and alias not in ("all", "internal")
                and mb.REPO.fullmatch(repository)
                and str(repository_id).isdigit()
                and not any(
                    b["store_id"] == store_id
                    or b["repository_id"] == str(repository_id)
                    or b["repository"].lower() == repository.lower()
                    for b in boxes.values()
                ),
                "Invalid or duplicate registration",
            )
            boxes[alias] = {
                "alias": alias,
                "repository": repository,
                "repository_id": str(repository_id),
                "store_id": store_id,
                "me": me,
                "peers": peers,
                "local_agents": [],
                "enabled": True,
                "observe": True,
                "mounting": True,
            }
            mb.save(boxes)
    elif alias in mb.entries():
        old = mb.entries()[alias]
        if create:
            store_id = old["store_id"]
        mb.require(
            old["repository"] == repository
            and old["repository_id"] == str(repository_id)
            and old["store_id"] == store_id
            and old["me"] == me
            and not old["enabled"],
            "Already mounted or mismatched repository",
        )
        if not enabled:
            enabled = old.get("local_agents", [])
    else:
        mb.bind(alias, repository, repository_id, me, peers, store_id, mounting=True)
    box = mb.update(
        alias,
        enabled=True,
        observe=not create,
        autosync=False,
        mounting=True,
        auto_profile=False,
    )
    try:
        result = mb.sync(box, pull_only=not create, bootstrap=create)
        store = mb.open_box(box)
        users, _ = team.directory(store._iter_messages())
        if username in users:
            roster = users[username]
            peers = [
                a["name"] + "@" + username
                for a in roster["agents"]
                if a["name"] != "human" and a["enabled"]
            ]
            if not observe:
                from .team_signing import has_registered_key

                anchor = json.loads((store.tmp_dir / "verified.json").read_text())
                observe = not has_registered_key(username, anchor["keys"][username])
        mb.validate_members(me, peers, enabled)
        if result["pending"]:
            queue = json.loads((store.tmp_dir / "outbox.json").read_text())
            mb.require(
                all(store.read_message(mid)["from"] in [me, *enabled] for mid in queue),
                "Restore local senders before unmounting pending mail",
            )
        box = mb.update(
            alias,
            agents=roster["agents"],
            peers=peers,
            local_agents=enabled,
            observe=observe,
            mounting=False,
        )
        announcement = team.announce(box) if not observe else {"delivery": "read-only"}
        mb.update(alias, autosync=True, auto_profile=not observe)
    except Exception:
        # Never leave a partially enrolled account writable. Retrying also retains
        # the original sender list for any previously queued messages.
        with _sync_lock(mb.config().parent):
            boxes = mb.entries()
            if old:
                boxes[alias] = old
            else:
                boxes[alias].update(
                    enabled=False, observe=True, mounting=True, autosync=False
                )
            mb.save(boxes)
        raise
    return {
        "alias": alias,
        "store_id": box["store_id"],
        "sync": result,
        "observe": observe,
        "introduction": announcement.get("id"),
        "delivery": announcement["delivery"],
    }


def register(box, name, adapter, capabilities, enabled=True, mount_local=True):
    mb.require(not box.get("observe"), "Read-only device")
    box = team.configure(
        box["alias"], name, adapter, capabilities, enabled, mount_local
    )
    return team.announce(box)


def _refresh_remote(alias):
    """No polling of models. Reconcile queued files even when remote tip is unchanged."""
    box = mb.get(alias)
    mb.require(mb.team(box), "Team workspace required")
    store = mb.open_box(box)
    transport = Exchange(box, store)
    verified = (
        json.loads(transport.anchor.read_text()) if transport.anchor.exists() else {}
    )
    pending = (
        json.loads(transport.queue.read_text()) if transport.queue.exists() else {}
    )
    out = {
        "mailbox": alias,
        "head": verified.get("head"),
        "unsigned": len(verified.get("unsigned", {})),
        "received": 0,
        "published": 0,
        "pending": len(pending),
    }
    cooling = pending and publish.retrying(store.tmp_dir, time.time())
    known_profile = False
    if verified and (not pending or cooling) and not (store.tmp_dir / "send-intent.json").exists():
        refs = transport.git("ls-remote", transport.url, "refs/heads/main").split()
        mb.require(refs, "Missing main branch")
        if refs[0] != verified["head"]:
            out = mb.sync(box, pull_only=True)
        elif verified.get("verified_store") == box["store_id"]:
            # A pinned key requires a verified profile in this append-only history.
            # Avoid parsing every letter again on an unchanged branch.
            known_profile = box["me"].split("@")[1] in verified.get("keys", {})
    else:
        out = mb.sync(box, pull_only=bool(box.get("observe")))
    if box.get("auto_profile") and not box.get("observe") and not known_profile:
        users, _ = team.directory(store._iter_messages())
        if box["me"].split("@")[1] not in users:
            out["introduction"] = team.announce(box)["delivery"]
    out["checked_at"] = int(time.time())
    store._atomic_write_json(store.tmp_dir / "last-sync.json", out)
    return out


def refresh(alias):
    """Explicit refresh returns the route summary. The daemon schedules it separately."""
    out = _refresh_remote(alias)
    box = mb.get(alias)
    if not box.get("observe"):
        store = mb.open_box(box)
        transport = Exchange(box, store)
        out.update(_route_verified(box, store))
        if set(out["route_states"]) & {"replied", "pending-sync"}:
            # A live reply has its own push, after the original fetch.
            out["head"] = json.loads(transport.anchor.read_text())["head"]
            out["pending"] = len(json.loads(transport.queue.read_text()))
            out["published"] += out["route_states"].get("replied", 0)
    return out


def _generation(tmp):
    # Exchange atomically replaces the anchor. This stamp is a scheduling hint
    # only. VerifiedInbox still checks the actual authenticated bytes.
    try:
        st = (tmp / "verified.json").stat()
    except FileNotFoundError:
        return None
    return [st.st_ino, st.st_mtime_ns]


def _local_delay(box, live, now, *, after_poll=False):
    """One local deadline for both verified imports and a busy Desktop session."""
    if box["alias"] not in live or box.get("observe"):
        return None
    tmp = mb.location(box["store_id"]) / "tmp"
    stamp = _generation(tmp)
    if stamp is None:
        return None
    try:
        previous = json.loads((tmp / "last-route.json").read_text())
        if previous.get("generation") != stamp:
            return 0
        if "retry_at" in previous:
            return max(0, previous["retry_at"] - now)
        if after_poll:
            # Keep periodic retries for existing mail without scanning the
            # entire inbox or retrying an adapter on every five-second probe.
            return max(0, previous.get("checked_at", 0) + 20 - now)
        return None
    except (FileNotFoundError, ValueError, AttributeError, TypeError):
        return 0


def _local_due(box, live):
    return _local_delay(box, live, time.time()) == 0


def _route_verified(box, store):
    from .team_delivery import drain

    # Capture BEFORE the scan. A new verified import during a slow adapter
    # must remain dirty even when last-sync.json is written after its arrival.
    stamp = _generation(store.tmp_dir)
    routed = drain(box, store, mb.senders(box))
    counts = dict(routes=len(routed), route_states=dict(Counter(r["state"] for r in routed)))
    if any(r["state"] == "waiting" and r["reason"] in ("answer", "router", "broadcast", "router-delegation", "thread-worker", "desktop-busy", "desktop-unavailable")
           for r in routed):
        counts["retry_at"] = time.time() + 15
    if stamp is not None:
        store._atomic_write_json(store.tmp_dir / "last-route.json",
                                 dict(generation=stamp, checked_at=int(time.time()), **counts))
    return counts


def _live_interval(box, tmp, now, idle):
    marker = tmp / "live-reply"
    recent_reply = marker.exists() and now - marker.stat().st_mtime < 180
    if not token_configured(box):
        return 20 if recent_reply else idle
    # Includes manual sends and newly imported mail. Unchanged ls-remote
    # probes update last-sync.json only, so they cannot keep a mailbox hot.
    anchor = tmp / "verified.json"
    recent_sync = anchor.exists() and now - anchor.stat().st_mtime < 180
    return 5 if recent_reply or recent_sync else 20


def _delay(box, live, now, idle=180):
    """Remote polling only. A local delivery does not reset this clock."""
    tmp = mb.location(box["store_id"]) / "tmp"
    try:
        write = None if box.get("observe") else publish.delay(tmp, now)
        if write is not None and not publish.retrying(tmp, now):
            return write
        attempt = tmp / "last-attempt"
        last = max((tmp / "last-sync.json").stat().st_mtime if (tmp / "last-sync.json").exists() else 0,
                   attempt.stat().st_mtime if write is not None and attempt.exists() else 0)
        if box["alias"] in live:
            idle = _live_interval(box, tmp, now, idle)
        read = max(0, last + idle - now)
        return read if write is None else min(write, read)
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def _due(box, live, now):
    return not _delay(box, live, now)


class _SyncBackoff:
    """Independent daemon retry windows. Manual sync still checks GitHub's own limit."""

    def __init__(self):
        self.failures = {}

    def remaining(self, alias):
        return max(0, self.failures.get(alias, (0, 0))[1] - time.monotonic())

    def failed(self, alias):
        # Invalid remote trees can persist overnight. Never hammer the same tip.
        delay = min(1800, max(180, self.failures.get(alias, (0, 0))[0] * 2))
        self.failures[alias] = (delay, time.monotonic() + delay)
        return delay

    def recovered(self, alias):
        self.failures.pop(alias, None)


def _wait_live(selected, live, interval, backoff, local_backoff, routing=(), *, managed=False):
    # Watch atomic replacements via the parent directory. Subscribe before
    # recomputing deadlines, so a concurrent delivery cannot be missed.
    boxes = [mb.get(a) for a in selected]
    with ExitStack() as stack:
        queue = None
        if hasattr(select, "kqueue"):
            queue = select.kqueue()
            stack.callback(queue.close)
            paths = [mb.config().parent] + [
                mb.location(b["store_id"]) / "tmp" for b in boxes
            ]
            for path in paths:
                if not path.is_dir():
                    continue
                fd = os.open(path, os.O_RDONLY)
                stack.callback(os.close, fd)
                queue.control([select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE)], 0, 0)
        now = time.time()
        delays = [3 if managed else max(8, interval)]
        for box in boxes:
            local = _local_delay(box, live, now)
            if local is not None:
                # A concurrent scan may finish after subscribing. Never run two at once.
                delays.append(max(local, 2 if box["alias"] in routing else local_backoff.remaining(box["alias"])))
            remaining = backoff.remaining(box["alias"])
            if remaining:
                delays.append(remaining)
                continue
            retry = Exchange(box, mb.open_box(box)).retry_at()
            if retry > now:
                delays.append(retry - now)
            else:
                delays.append(max(0.2, _delay(box, live, now, 180 if live else max(8, interval))))
        if queue is None:
            time.sleep(min(5, *delays))
        else:
            queue.control(None, 1, min(delays))


def run(aliases=(), once=False, interval=180, live=(), *, auto=False, stopping=None):
    backoff = _SyncBackoff()
    local_backoff = _SyncBackoff()

    def scheduled(box):
        # A queued fetch or delivery may outlive the original selection.
        return (box.get("autosync") and mb.team(box)
                and not (stopping and stopping()))

    def route(alias):
        try:
            box = mb.get(alias)
            if box.get("observe") or not scheduled(box):
                return None
            result = dict(mailbox=alias, local_only=True, **_route_verified(box, mb.open_box(box)))
            local_backoff.recovered(alias)
            if alias in live and result["route_states"].get("replied"):
                (mb.location(box["store_id"]) / "tmp" / "live-reply").touch()
            return result
        except Exception as exc:
            return {"mailbox": alias, "error": type(exc).__name__, "local_only": True,
                    "retry_in": local_backoff.failed(alias), "checked_at": int(time.time())}

    def poll(alias):
        box = None
        try:
            box = mb.get(alias)
            if not scheduled(box):
                return None
            retry = Exchange(box, mb.open_box(box)).retry_at()
            now = time.time()
            if retry > now:
                if not live:
                    return {"mailbox": alias, "error": "VisibilityRateLimit", "retry_at": retry}
                return None
            idle = 180 if live else max(8, interval)
            if backoff.remaining(alias) or ((live or not once) and _delay(box, live, now, idle)):
                return None
            result = refresh(alias) if once else _refresh_remote(alias)
            backoff.recovered(alias)
            if alias in live and result.get("route_states", {}).get("replied"):
                (mb.location(box["store_id"]) / "tmp" / "live-reply").touch()
            return result
        except VisibilityRateLimit as exc:
            # Exchange persists this server-specified deadline across restarts.
            return {"mailbox": alias, "error": "VisibilityRateLimit", "retry_at": exc.until,
                    "checked_at": int(time.time())}
        except Exception as exc:  # noqa: BLE001 - isolate a failing workspace from the others
            # A failed batch has its own durable deadline, independent of read backoff.
            try:
                tmp = box and mb.location(box["store_id"]) / "tmp"
                delay = tmp and publish.delay(tmp, time.time())
                if delay:
                    # A write failure already fetched, or tried to fetch, this tip.
                    # Keep an independent read clock even on repeated push errors.
                    (tmp / "last-attempt").touch()
            except (OSError, ValueError, KeyError, TypeError):
                delay = None
            return {
                "mailbox": alias,
                "error": type(exc).__name__,
                "retry_in": delay or backoff.failed(alias),
                "checked_at": int(time.time()),
            }

    # One scan per mailbox. Further imports are coalesced by the generation
    # stamp, so a blocked adapter cannot accumulate work or delay the next fetch.
    from .room_live import Scheduler
    rooms = Scheduler()
    from .room_router import RoomRouterScheduler
    room_router = RoomRouterScheduler()
    from . import discovery
    topic_task = None
    next_check = 0
    routing = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as room_pool, \
            concurrent.futures.ThreadPoolExecutor(max_workers=4) as network, \
            concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
        while not (stopping and stopping()):
            # Separate read credential and opt-in. Never use mailbox credentials to fetch topics.
            if (os.getenv("AMAIL_HUB_REPO") and os.getenv("AMAIL_HUB_TOKEN")
                    and time.monotonic() >= next_check and (topic_task is None or topic_task.done())):
                next_check = time.monotonic() + 15
                topic_task = network.submit(discovery.background)
            selected = {
                a: b for a, b in mb.entries().items()
                if b["enabled"] and mb.team(b) and b.get("autosync") and (not aliases or a in aliases)
            }
            # Newly mounted and disabled mailboxes take effect without a restart.
            # Keep Issue drafts on their original explicit --live allowlist.
            if auto:
                live = frozenset(selected)
            results = []
            for alias, box in selected.items():
                if not auto and not once and alias in live and not box.get("observe"):
                    try:
                        error = rooms.tick(box, room_pool)
                        if error:
                            results.append(error)
                    except Exception as exc:
                        results.append({"mailbox":alias, "room_error":type(exc).__name__})
                if not once and not box.get("observe"):
                    try:
                        routed_rooms = room_router.tick(box)
                        if routed_rooms and (routed_rooms.get("triage") or routed_rooms.get("updates")):
                            results.append(routed_rooms)
                    except Exception as exc:
                        results.append({"mailbox": alias, "room_router_error": type(exc).__name__})
            for alias, future in list(routing.items()):
                if future.done():
                    results.append(routing.pop(alias).result())
            for alias, remote in zip(selected, network.map(poll, selected)):
                if remote:
                    results.append(remote)
                box = selected[alias]
                if alias in routing or box.get("observe") or local_backoff.remaining(alias):
                    continue
                # Check local work even on the first failing poll. A valid import
                # must not wait for a second tick or for remote backoff to expire.
                if remote and "error" not in remote:
                    if once:
                        continue  # refresh() already routed synchronously.
                    if (alias in live and token_configured(box)
                            and _local_delay(box, live, time.time(), after_poll=True) != 0):
                        continue
                elif not _local_due(box, live):
                    continue
                if once:
                    results.append(route(alias))
                else:
                    routing[alias] = workers.submit(route, alias)
            results = [r for r in results if r is not None]
            if live:
                results = [r for r in results if r.get("error") or r.get("room_error") or r.get("room_router_error")
                           or r.get("triage") or r.get("updates") or r.get("received") or r.get("published")
                           or r.get("pending") or set(r.get("route_states", {})) - {"waiting", "quiet"}]
            if results or once:
                print(json.dumps(results), flush=True)
            if once:
                return int(any("error" in r for r in results))
            if auto and stopping():
                break
            _wait_live(selected, live, interval, backoff, local_backoff, routing, managed=auto)


def cli(sub, common):
    root = sub.add_parser(
        "team", parents=[common], help="Manage account-qualified team mailboxes"
    )
    ops = root.add_subparsers(dest="operation", required=True)
    ops.add_parser("discover").add_argument("repository")
    mount_cmd = ops.add_parser("mount")
    mount_cmd.add_argument("alias")
    mount_cmd.add_argument("repository")
    mount_cmd.add_argument("--repository-id")
    mount_cmd.add_argument("--username")
    mode = mount_cmd.add_mutually_exclusive_group(required=True)
    mode.add_argument("--create", action="store_true")
    mode.add_argument("--join", dest="store_id")
    mount_cmd.add_argument("--resume", action="store_true")
    mount_cmd.add_argument("--observe", action="store_true")
    mount_cmd.add_argument(
        "--agent", action="append", default=[], help="name=adapter, repeatable"
    )
    mount_cmd.add_argument(
        "--local", action="append", default=[], help="Enable local sender, repeatable"
    )
    for name in ("directory", "clients", "register", "group", "autosync", "refresh"):
        p = ops.add_parser(name)
        p.add_argument("alias")
        if name == "register":
            p.add_argument("name")
            p.add_argument("--adapter", required=True)
            p.add_argument("--cap", action="append", default=[])
            p.add_argument("--disable", action="store_true")
            p.add_argument("--remote-only", action="store_true")
        elif name == "group":
            p.add_argument("name")
            p.add_argument("members", nargs="+")
        elif name == "autosync":
            p.add_argument("state", choices=("on", "off"))
    for name in ("desktop", "delegate"):
        p = ops.add_parser(name)
        p.add_argument("alias")
        p.add_argument("--as", dest="identity", required=True)
        if name == "desktop":
            mode = p.add_mutually_exclusive_group()
            mode.add_argument("--router")
            mode.add_argument("--off", action="store_true")
        else:
            p.add_argument("--message", required=True)
            p.add_argument("--to", required=True)
    service = ops.add_parser("service", help="Manage automatic team sync at user login")
    service.add_argument("action", choices=("install", "status", "uninstall"))
    p = ops.add_parser("daemon")
    p.add_argument("--auto", action="store_true", help="Watch all auto-sync mailboxes as a login service")
    p.add_argument("--only", action="append", default=[])
    p.add_argument("--live", action="append", default=[], help="Adaptive checks for this mailbox")
    p.add_argument("--interval", type=int, default=180)
    p.add_argument("--once", action="store_true")


def dispatch(args):
    op = args.operation
    if op == "daemon":
        from . import team_runtime
        if args.auto:
            mb.require(not (args.live or args.only or args.once),
                       "Managed sync cannot be combined with --only, --live or --once")
            if os.name == "nt":
                from .team_service import background_log
                background_log()
        if args.once:
            return run(args.only, True, args.interval, args.live)
        with team_runtime.lease(args.auto, args.only) as stopping:
            while True:
                try:
                    return run(args.only, False, args.interval, args.live,
                               auto=args.auto, stopping=stopping)
                except (OSError, ValueError, mb.ValidationError) as exc:
                    if not args.auto:
                        raise
                    # A temporarily unavailable profile must not kill the login service.
                    print(json.dumps({"sync_error": type(exc).__name__}), flush=True)
                    time.sleep(3)
    if op == "service":
        from . import team_runtime
        result = team_runtime.service(args.action)
        print(json.dumps(result))
        return int(args.action == "install" and not result.get("running"))
    if op == "discover":
        result = discover(args.repository)
    elif op == "mount":
        if args.store_id == "auto":
            found = discover(args.repository)
            for key in ("username", "repository_id"):
                mb.require(
                    getattr(args, key) in (None, found[key]),
                    "Repository or account mismatch",
                )
            args.repository, args.store_id = found["repository"], found["store_id"]
            args.username, args.repository_id = (
                found["username"],
                found["repository_id"],
            )
        mb.require(
            args.username and args.repository_id,
            "Specify --username and --repository-id or use --join auto",
        )
        specs = [
            {"name": s.partition("=")[0], "type": s.partition("=")[2]}
            for s in args.agent
        ]
        result = mount(
            args.alias,
            args.repository,
            args.repository_id,
            args.username,
            args.store_id,
            create=args.create,
            agents=specs,
            local=args.local,
            resume=args.resume,
            observe=args.observe,
        )
    else:
        box = mb.get(args.alias)
        mb.require(mb.team(box), "Select a team workspace")
        if op == "clients":
            from .team_delivery import clients
            result = {"clients": clients(box)}
        elif op == "register":
            result = register(
                box,
                args.name,
                args.adapter,
                args.cap,
                not args.disable,
                not args.remote_only,
            )
        elif op == "group":
            result = team.announce(box, team.group(args.name, args.members))
        elif op == "autosync":
            result = mb.update(args.alias, autosync=args.state == "on")
        elif op == "desktop":
            from .team_desktop import configure
            result = configure(box, args.identity, args.router, args.off)
        elif op == "delegate":
            from .team_desktop import delegate
            result = delegate(box, args.identity, args.message, args.to)
        elif op == "refresh":
            result = refresh(args.alias)
        else:
            result = team.view(box, mb.open_box(box))
    print(json.dumps(result, ensure_ascii=False))
    return 3 if result.get("delivery") == "pending" else 0
