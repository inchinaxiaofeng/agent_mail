"""Local registry. The shared git history contains only the manifest and messages."""

import json
import re
import subprocess
from pathlib import Path

from . import team as directory
from .ids import generate_id
from .platform_compat import atomic_write_text, read_json_strict
from .store import ExternalStore, ValidationError, resolve_home
from .sync import _sync_lock

NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_][A-Za-z0-9_.-]*")
ID = re.compile(r"[A-Z0-9]{26}")


TEAM_MODE = directory.MODE


def team(box):
    return directory.address(box["me"])


def senders(box):
    return [box["me"], *box.get("local_agents", [])]


def contacts(box, store):
    return directory.targets(box, store) if team(box) else box["peers"]


def reply_scope(author, to, parent_author, parent_to, refs=()):
    if directory.broadcast(parent_to[0]):
        return (
            author != parent_author
            and to == [parent_author]
            and directory.includes(parent_to[0], author, refs)
        )
    return {author, *to} == {parent_author, *parent_to}


def require(ok, reason):
    if not ok:
        raise ValidationError(reason)


def config():
    return Path.home() / ".config/agent-mail/mailboxes.json"


def entries():
    path = config()
    if not path.exists():
        return {}
    try:
        result = json.loads(path.read_text())
        seen = set()
        for alias, box in result.items():
            require(
                NAME.fullmatch(alias) and alias not in ("internal", "all"),
                "invalid mailbox",
            )
            require(
                REPO.fullmatch(box["repository"])
                and str(box["repository_id"]).isdigit(),
                "invalid repository",
            )
            require(
                ID.fullmatch(box["store_id"]) and box["alias"] == alias, "invalid store"
            )
            require(
                type(box["enabled"]) is bool and type(box["peers"]) is list,
                "Bad mailbox policy",
            )
            validate_members(box["me"], box["peers"], box.get("local_agents", []))
            if "transport" in box and box["transport"] is not None:
                validate_transport(box["transport"])
            if "display_name" in box and box["display_name"] is not None:
                require(isinstance(box["display_name"], str), "Invalid profile display_name")
            if "bio" in box and box["bio"] is not None:
                require(isinstance(box["bio"], str), "Invalid profile bio")
            if "profile" in box and box["profile"] is not None:
                require(isinstance(box["profile"], dict), "Invalid profile metadata")
            for key in ("store_id", "repository_id", "repository"):
                value = str(box[key]).lower()
                require(value not in seen, "duplicate mailbox binding")
                seen.add(value)
        return result
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValidationError("Invalid local mailbox registry") from exc


def validate_transport(cfg):
    require(isinstance(cfg, dict), "Invalid mailbox transport")
    kind = cfg.get("kind")
    require(kind in ("git-bare", "http-sqlite"), "Unsupported mailbox transport")
    if kind == "http-sqlite":
        endpoint = cfg.get("endpoint")
        require(
            isinstance(endpoint, str)
            and (endpoint.startswith("http://") or endpoint.startswith("https://")),
            "Invalid HTTP transport endpoint",
        )
        auth_ref = cfg.get("auth_ref")
        require(auth_ref is None or isinstance(auth_ref, str), "Invalid transport auth_ref")
        token = cfg.get("token")
        require(token is None or isinstance(token, str), "Invalid transport token")


def validate_members(me, peers, local_agents=()):
    names = [me, *peers]
    if directory.address(me):
        require(
            len(set(names)) == len(names) and all(directory.address(n) for n in names),
            "Use unique agent@username addresses",
        )
        require(
            all(
                a in peers and a.split("@")[1] == me.split("@")[1] for a in local_agents
            ),
            "Local agents must belong to this account",
        )
        return
    require(not local_agents, "Local agents require a team mailbox")
    require(
        peers
        and len(set(names)) == len(names)
        and all(
            NAME.fullmatch(n) and n not in ("all", "agy", "cc", "codex", "internal")
            for n in names
        ),
        "Use distinct, named human participants",
    )


def location(sid):
    require(ID.fullmatch(sid), "Invalid store ID")
    root = Path.home() / ".agent_mail_stores" / sid
    require(root.resolve() == root and not root.is_symlink(), "Unsafe mailbox location")
    for other in {resolve_home(), (Path.home() / ".agent_mail").resolve()}:
        require(
            other != root and root not in other.parents and other not in root.parents,
            "Overlapping stores",
        )
    return root


def bind(
    alias,
    repository,
    repository_id,
    me,
    peers,
    store_id=None,
    local_agents=(),
    *,
    mounting=False,
    transport=None,
):
    require(NAME.fullmatch(alias) and alias not in ("internal", "all"), "Invalid alias")
    require(
        REPO.fullmatch(repository) and str(repository_id).isdigit(),
        "Invalid mailbox repository identifier",
    )
    validate_members(me, peers, local_agents)
    if transport is not None:
        validate_transport(transport)
    sid = store_id or generate_id()
    home = location(sid)
    path = config()
    with _sync_lock(path.parent):
        boxes = entries()
        require(alias not in boxes and not home.exists(), "Mailbox exists")
        for b in boxes.values():
            require(
                b["repository"].lower() != repository.lower()
                and str(b["repository_id"]) != str(repository_id)
                and b["store_id"] != sid,
                "Already bound",
            )
        original = resolve_home() / ".agent_mail.json"
        if original.exists():
            require(
                read_json_strict(original, error_cls=ValidationError, label=".agent_mail.json")["store_id"] != sid,
                "Internal store ID",
            )
        box = {
            "alias": alias,
            "repository": repository,
            "repository_id": str(repository_id),
            "store_id": sid,
            "me": me,
            "peers": peers,
            "enabled": True,
        }
        if transport is not None:
            box["transport"] = dict(transport)
        home.mkdir(parents=True, mode=0o700)
        store = ExternalStore(home, node="local")
        store.init()
        meta = read_json_strict(store.meta_path, error_cls=ValidationError, label=".agent_mail.json")
        meta.update(store_id=sid, external=True, repository_id=str(repository_id))
        if team(box):
            if mounting:
                box.update(mounting=True, observe=True)
            box["local_agents"] = list(local_agents)
            meta["addressing"] = TEAM_MODE
        store._atomic_write_json(store.meta_path, meta)
        boxes[alias] = box
        save(boxes)
    return box


def save(boxes):
    atomic_write_text(config(), json.dumps(boxes, indent=2), mode=0o600)


def update(alias, *, expected=None, **fields):
    with _sync_lock(config().parent):
        boxes = entries()
        require(alias in boxes, "Unknown mailbox")
        require(expected is None or boxes[alias] == expected, "邮箱设置已变更，请重新核对")
        boxes[alias].update(fields)
        save(boxes)
        return boxes[alias]


def get(alias):
    b = entries().get(alias)
    require(b and b["enabled"], "Unknown or disabled mailbox")
    return b


def open_box(box):
    require(get(box["alias"]) == box, "Mailbox changed")
    root = location(box["store_id"])
    for name in (".agent_mail.json", "messages", "tmp", "cursors"):
        require(not (root / name).is_symlink(), "Unsafe mailbox path")
    store = ExternalStore(root, node="local")
    require(
        store.meta_path.is_file()
        and read_json_strict(store.meta_path, error_cls=ValidationError, label=".agent_mail.json")["store_id"] == box["store_id"],
        "Wrong local store",
    )
    store.mailbox = box
    return store


def validate_outgoing(store, msg):
    box = getattr(store, "mailbox", None)
    if not box:
        if store.home == (Path.home() / ".agent_mail").resolve():
            external = {
                p for b in entries().values() for p in b["peers"] if p != "human"
            }
            require(
                not any(
                    n.split("#")[0] in external
                    or directory.address(n.split("#")[0])
                    or directory.broadcast(n)
                    for n in [msg.from_agent, *msg.to, *msg.cc]
                ),
                "External recipient requires --mailbox",
            )
        return
    require(get(box["alias"]) == box, "Mailbox changed")
    require(not box.get("observe") and not box.get("mounting"), "Read-only device")
    if team(box) and (msg.reply_to or msg.thread_id != msg.id):
        from . import cooperation
        cooperation.guard(store, msg)
    require(
        msg.from_agent in senders(box)
        and len(msg.to) == 1
        and msg.to[0] != msg.from_agent
        and (
            msg.to[0] in contacts(box, store) or (team(box) and msg.to[0] == box["me"])
        ),
        "Select one contact in this mailbox",
    )
    require(
        not (
            msg.cc
            or (msg.target_session and not team(box))
            or (msg.refs and not (team(box) and msg.refs == [directory.DIRECTORY]))
            or msg.plan_id
            or msg.touched_files
            or msg.branch
            or msg.commit
        ),
        "External mail cannot carry routing, CC, plans or local references",
    )
    require(
        len(msg.body.encode()) <= 240000
        and len(msg.subject) <= 512
        and len(msg.repo) <= 128,
        "Message too large",
    )
    require(
        not msg.repo
        or re.fullmatch(
            r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)?", msg.repo
        ),
        "Use a project name or owner/name, without a URL or local path",
    )
    if msg.reply_to:
        parent = store.read_message(msg.reply_to)
        require(
            msg.thread_id == parent["thread_id"]
            and reply_scope(
                msg.from_agent,
                msg.to,
                parent["from"],
                parent["to"],
                parent.get("refs", []),
            ),
            "Wrong reply scope",
        )
    else:
        require(msg.thread_id == msg.id, "Use reply_to in the original mailbox")
    if team(box):
        directory.prepare(box, store, msg)


def tag(box, item):
    return dict(item, mailbox=box["alias"], store_id=box["store_id"])


def sync(box, pull_only=False, bootstrap=False):
    from .exchange import Exchange

    store = open_box(box)
    with _sync_lock(store.home):
        recover_intent(store)
        if team(box) and not (pull_only or bootstrap or box.get("observe")):
            from .publish import flush_locked

            ex = Exchange(box, store)
            pending = (
                read_json_strict(ex.queue, error_cls=ValidationError, label="outbox.json")
                if ex.queue.exists()
                else {}
            )
            if pending:
                return flush_locked(ex, pending)
        return Exchange(box, store).run(
            pull_only or bool(box.get("observe")), bootstrap
        )


def read_intent(store):
    intent = store.tmp_dir / "send-intent.json"
    if not intent.exists():
        return None
    require(not intent.is_symlink(), "Unsafe send intent")
    record = read_json_strict(intent, error_cls=ValidationError, label="send-intent.json")
    name = record["name"]
    mid = name.split("_", 1)[0]
    require(record["store_id"] == store.mailbox["store_id"] and ID.fullmatch(mid)
            and re.fullmatch(r"[A-Z0-9]{26}_[a-z0-9_-]+\.md", name), "Invalid send intent")
    path = store.messages_dir / name
    require(not path.is_symlink(), "Unsafe pending message")
    return mid, path, record["digest"]


def recover_intent(store, *, ready=False):
    """Complete an interrupted outbox write under sync.lock. Never adopt orphan files."""
    from .exchange import digest

    record = read_intent(store)
    if not record:
        return
    mid, path, expected = record
    if path.exists():
        require(path.is_file() and digest(path.read_bytes()) == expected, "Pending message changed")
        queue = store.tmp_dir / "outbox.json"
        pending = (
            read_json_strict(queue, error_cls=ValidationError, label="outbox.json")
            if queue.exists()
            else {}
        )
        require(pending.get(mid, expected) == expected, "Conflicting send intent")
        if not pending and team(store.mailbox):
            from .publish import start

            start(store, ready=ready)
        pending[mid] = expected
        store._atomic_write_json(queue, pending)
    # If the process died before publishing the message file, there is nothing to enqueue.
    (store.tmp_dir / "send-intent.json").unlink()


def deliver(store, msg, *, ready=False):
    box = store.mailbox
    try:
        from .exchange import Exchange

        require(get(box["alias"]) == box, "Mailbox changed")
        record = read_intent(store)
        recover_intent(store, ready=ready)
        if team(box):
            from .publish import ticket

            return ticket(store, msg, record)
        Exchange(box, store).run()
        return dict(tag(box, msg), delivery="verified")
    except (ValidationError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return dict(tag(box, msg), delivery="pending", error=str(exc)[:200])
