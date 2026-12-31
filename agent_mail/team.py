"""Workspace-local directory and account-qualified Agent Mail addresses."""

import json
import re

from .platform_compat import read_json_strict
from .store import ValidationError

NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
USER = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?")
ADDRESS = re.compile(NAME.pattern + "@" + USER.pattern)
RESERVED = {"all", "agents", "internal"}
MODE = "github-agent-v2"
MODES = ("github-agent-v1", MODE)
DIRECTORY = "amail:directory:v1"
SYSTEM_INVITE_PREFIX = "[amail-invite:v1] "
MEMBER = "amail:member:"
BROADCASTS = ("all@all", "human@all", "agents@all")
MAX_DISPLAY_NAME = 60
MAX_BIO = 200


def _clean_profile_text(value, field, max_len):
    if value is None:
        return ""
    check(isinstance(value, str), f"Invalid {field}")
    cleaned = value.strip()
    check(len(cleaned) <= max_len, f"{field} must be <= {max_len} characters")
    check(
        not any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned),
        f"Invalid {field}",
    )
    return cleaned


def check(ok, message):
    if not ok:
        raise ValidationError(message)


def address(value):
    if not isinstance(value, str) or not ADDRESS.fullmatch(value):
        return False
    agent, user = value.split("@")
    return agent not in RESERVED and user != "all" and "--" not in user


def broadcast(value):
    return (
        value in BROADCASTS
        or (value.startswith("all@") and address("human@" + value[4:]))
        or (value.startswith("#") and bool(NAME.fullmatch(value[1:])))
    )


def includes(target, recipient, refs):
    if not address(recipient):
        return False
    name, user = recipient.split("@")
    return (
        target in ("all@all", "all@" + user, recipient)
        or target == ("human@all" if name == "human" else "agents@all")
        or (target.startswith("#") and MEMBER + recipient in refs)
    )


def is_directory_message(msg) -> bool:
    """Return True if msg (Message object or summary dict) is a team directory control packet."""
    if isinstance(msg, dict):
        refs = msg.get("refs") or ()
    else:
        refs = getattr(msg, "refs", ()) or ()
    return DIRECTORY in refs


def is_system_message(msg) -> bool:
    """Return True if msg is a directory control packet or raw invitation control packet."""
    if is_directory_message(msg):
        return True
    subject = (
        msg.get("subject", "")
        if isinstance(msg, dict)
        else getattr(msg, "subject", "")
    ) or ""
    return isinstance(subject, str) and subject.startswith(SYSTEM_INVITE_PREFIX)


def format_directory_summary(msg) -> str:
    """Render a compact human-readable summary for a directory control packet."""
    body = msg.get("body", "") if isinstance(msg, dict) else getattr(msg, "body", "")
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    if data.get("kind") == "profile":
        username = data.get("username", "")
        header = " · ".join(p for p in (data.get("display_name"), data.get("bio")) if p)
        agents = []
        for a in data.get("agents") or ():
            if not isinstance(a, dict):
                continue
            label = f"{a.get('name', '')}@{username}"
            if a.get("enabled") is False:
                label += " (已停用)"
            agents.append(label)
        parts = [p for p in (header, ", ".join(agents)) if p]
        return " · ".join(parts)
    if data.get("kind") == "group":
        members = ", ".join(str(m) for m in (data.get("members") or ()))
        return f"#{data.get('name', '')} · {members}" if members else f"#{data.get('name', '')}"
    return ""


def is_broadcast_for(msg, identity):
    """An ordinary, signed team broadcast addressed to this Agent at send time."""
    return (
        len(msg.to) == 1
        and broadcast(msg.to[0])
        and not identity.startswith("human@")
        and msg.from_agent != identity
        and not msg.cc and not msg.target_session
        and not is_directory_message(msg)
        and includes(msg.to[0], identity, msg.refs)
    )


def profile(username, specs, *, display_name="", bio=""):
    check(address("human@" + username), "Invalid team username")
    clean_display_name = _clean_profile_text(display_name, "display_name", MAX_DISPLAY_NAME)
    clean_bio = _clean_profile_text(bio, "bio", MAX_BIO)
    agents = []
    for spec in specs:
        name = spec["name"]
        kind = spec.get("type", "custom")
        caps = spec.get("capabilities", [])
        enabled = spec.get("enabled", True)
        check(
            address(name + "@" + username)
            and NAME.fullmatch(kind)
            and type(enabled) is bool
            and isinstance(caps, list)
            and len(caps) <= 32
            and all(isinstance(c, str) and 0 < len(c) <= 128 for c in caps),
            "Invalid agent profile",
        )
        check(
            name != "human" or (kind == "human" and enabled), "Human owner is required"
        )
        agents.append(
            {"name": name, "type": kind, "capabilities": caps, "enabled": enabled}
        )
    names = {s["name"] for s in agents}
    check(
        "human" in names and len(names) == len(agents) <= 100,
        "Duplicate or missing owner",
    )
    result = {
        "kind": "profile",
        "username": username,
        "agents": sorted(agents, key=lambda a: a["name"]),
    }
    if clean_display_name:
        result["display_name"] = clean_display_name
    if clean_bio:
        result["bio"] = clean_bio
    return result


def group(name, members):
    check(
        NAME.fullmatch(name)
        and isinstance(members, list)
        and 0 < len(members) <= 100
        and all(address(a) for a in members),
        "Invalid group",
    )
    return {"kind": "group", "name": name, "members": sorted(set(members))}


def directory(messages):
    users, groups, owners = {}, {}, {}
    for m in sorted(messages, key=lambda item: item.id):
        if DIRECTORY not in m.refs:
            continue
        row, kind = directory_entry(m, users, owners)
        if kind == "profile":
            users[row["username"]] = row
        else:
            groups[row["name"]] = row
    return users, groups


def view(box, store, roster=None):
    users, groups = roster if roster is not None else directory(store._iter_messages())
    members = []
    for username, row in sorted(users.items()):
        agents = [
            dict(a, address=a["name"] + "@" + username, status="unknown")
            for a in row["agents"]
        ]
        members.append(
            {
                "username": username,
                "display_name": row.get("display_name", ""),
                "bio": row.get("bio", ""),
                "agents": agents,
            }
        )
    return {"team": True, "members": members, "groups": list(groups.values())}


def targets(box, store, roster=None):
    users, groups = roster if roster is not None else directory(store._iter_messages())
    names = dict.fromkeys(box["peers"])
    for user, row in users.items():
        for agent in row["agents"]:
            key = agent["name"] + "@" + user
            if agent["enabled"]:
                names[key] = None
            else:
                names.pop(key, None)
    return [
        *names,
        *("#" + g for g in groups),
        *("all@" + u for u in users),
        *BROADCASTS,
    ]


def local_profile(box):
    owner = box["me"].split("@")[1]
    specs = box.get("agents")
    if specs is None:
        specs = [{"name": "human", "type": "human"}]
        for a in [box["me"], *box["peers"]]:
            name, user = a.split("@")
            if user == owner and name != "human":
                specs.append({"name": name, "type": "custom"})
    meta = box.get("profile") if isinstance(box.get("profile"), dict) else {}
    display_name = box["display_name"] if "display_name" in box else meta.get("display_name", "")
    bio = box["bio"] if "bio" in box else meta.get("bio", "")
    return profile(owner, specs, display_name=display_name, bio=bio)


def update_profile(alias, *, display_name=None, bio=None):
    """Persist the local owner's self-published display_name and bio in mailboxes.json."""
    from . import mailboxes as mb
    from .sync import _sync_lock

    with _sync_lock(mb.config().parent):
        boxes = mb.entries()
        mb.require(alias in boxes, "Unknown mailbox")
        box = boxes[alias]
        check(
            box["enabled"]
            and not box.get("observe")
            and mb.team(box)
            and box["me"].startswith("human@"),
            "Select the team account owner",
        )
        own = local_profile(box)
        next_name = own.get("display_name", "") if display_name is None else display_name
        next_bio = own.get("bio", "") if bio is None else bio
        validated = profile(
            own["username"],
            own["agents"],
            display_name=next_name,
            bio=next_bio,
        )
        box["display_name"] = validated.get("display_name", "")
        box["bio"] = validated.get("bio", "")
        if "profile" in box:
            box["profile"] = {
                "display_name": box["display_name"],
                "bio": box["bio"],
            }
        mb.save(boxes)
        return box


def configure(alias, name, adapter, capabilities=(), enabled=True, mount=True):
    """Public capabilities never enable process execution. Receivers register separately."""
    from . import mailboxes as mb
    from .sync import _sync_lock

    with _sync_lock(mb.config().parent):
        boxes = mb.entries()
        box = boxes[alias]
        check(
            box["enabled"]
            and not box.get("observe")
            and box["me"].startswith("human@")
            and name != "human",
            "Select the team account owner",
        )
        own = local_profile(box)
        specs = [s for s in own["agents"] if s["name"] != name]
        specs.append(
            {
                "name": name,
                "type": adapter,
                "capabilities": list(capabilities),
                "enabled": enabled,
            }
        )
        agents = profile(own["username"], specs)["agents"]
        addr = name + "@" + own["username"]
        if addr in box.get("local_agents", []) and not (mount and enabled):
            store = mb.open_box(box)
            queue = store.tmp_dir / "outbox.json"
            pending = (
                read_json_strict(queue, error_cls=ValidationError, label="outbox.json")
                if queue.exists()
                else {}
            )
            check(
                not any(store.read_message(mid)["from"] == addr for mid in pending),
                "Sync pending mail before unmounting this agent",
            )
        box["agents"] = agents
        box["local_agents"] = [a for a in box.get("local_agents", []) if a != addr]
        box["peers"] = [a for a in box["peers"] if a != addr]
        if enabled:
            box["peers"].append(addr)
            if mount:
                box["local_agents"].append(addr)
        mb.validate_members(box["me"], box["peers"], box["local_agents"])
        mb.save(boxes)
        return box


def _verify_one_message(box, m, users, owners, keys, groups, trusted, unchanged, verify_fn):
    check(
        address(m.from_agent)
        and len(m.to) == 1
        and (address(m.to[0]) or broadcast(m.to[0])),
        "Expected qualified addressing",
    )
    owner = m.from_agent.split("@")[1]
    # Only reuse a verified signature for identical pinned bytes. Replay the
    # complete signed roster and per-message authorization in chronological order.
    pub = trusted.get(owner) if m.id in unchanged else None
    if not pub:
        pub = verify_fn(box["store_id"], m)
    check(keys.get(owner, pub) == pub, "Account signing key changed")
    tags = m.refs[:-2]
    target = m.to[0]
    if tags == [DIRECTORY]:
        check(
            not m.target_session and not m.expects_reply,
            "Directory cannot trigger a job",
        )
        item, collection = directory_entry(m, users, owners)
        if collection == "profile":
            keys[owner] = pub
            users[owner] = item
        else:
            # A client can compose offline against an earlier signed roster.
            # Only accept a complete snapshot published by the group owner.
            snapshot = tuple(MEMBER + a for a in item["members"])
            groups.setdefault(item["name"], set()).add(snapshot)
    else:
        check(
            owner in users
            and any(
                s["enabled"] and s["name"] + "@" + owner == m.from_agent
                for s in users[owner]["agents"]
            ),
            "Unregistered sender",
        )
        if target.startswith("#"):
            g = groups.get(target[1:])
            check(g and tuple(tags) in g, "Group snapshot mismatch")
        else:
            check(not tags, "Unexpected team metadata")
        check(
            not m.target_session
            or (
                address(target)
                and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", m.target_session)
            ),
            "Invalid destination session",
        )


def _export_team_state(users, owners, groups):
    return {
        "users": users,
        "owners": owners,
        "groups": {name: [list(s) for s in snaps] for name, snaps in groups.items()},
    }


def _import_team_state(state):
    if not state:
        return {}, {}, {}
    users = {k: dict(v) for k, v in state.get("users", {}).items()}
    owners = dict(state.get("owners", {}))
    groups = {
        name: {tuple(s) for s in snaps}
        for name, snaps in state.get("groups", {}).items()
    }
    return users, owners, groups


def verify_messages_with_state(box, messages, trusted, *, unchanged=(), state=None):
    """Verify messages and return (keys, serializable_team_state).

    When `state` is provided (from a prior verified snapshot), only `messages`
    (the incremental delta) are verified against the cached roster state.
    """
    from .team_signing import verify

    ordered = sorted(messages, key=lambda m: m.id)
    users, owners, groups = _import_team_state(state)
    keys = dict(trusted)
    for m in ordered:
        _verify_one_message(box, m, users, owners, keys, groups, trusted, unchanged, verify)
    return keys, _export_team_state(users, owners, groups)


def verify_messages(box, messages, trusted, *, unchanged=()):
    keys, _ = verify_messages_with_state(box, messages, trusted, unchanged=unchanged)
    return keys


def directory_entry(m, users, owners):
    try:
        row = json.loads(m.body)
        owner = m.from_agent.split("@")[1]
        check(
            m.to == ["all@all"]
            and m.type == "note"
            and not m.reply_to
            and m.from_agent == "human@" + owner,
            "Invalid directory author",
        )
        if row["kind"] == "profile":
            check(owner == row["username"], "Wrong profile owner")
            return (
                profile(
                    owner,
                    row["agents"],
                    display_name=row.get("display_name", ""),
                    bio=row.get("bio", ""),
                ),
                "profile",
            )
        check(row["kind"] == "group" and owner in users, "Unknown directory event")
        spec = group(row["name"], row["members"])
        check(owners.setdefault(row["name"], owner) == owner, "Wrong group owner")
        return dict(spec, owner=owner), "group"
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValidationError("Invalid directory announcement") from exc


def prepare(box, store, msg):
    from .team_signing import sign

    check(
        not msg.target_session
        or (
            address(msg.to[0])
            and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", msg.target_session)
        ),
        "Invalid destination session",
    )
    users, groups = directory(store._iter_messages())
    user = msg.from_agent.split("@")[1]
    if msg.refs == [DIRECTORY]:
        directory_entry(msg, users, {n: g["owner"] for n, g in groups.items()})
        check(not msg.expects_reply, "No automatic replies to directory entries")
    else:
        check(
            user in users
            and any(
                a["enabled"] and a["name"] + "@" + user == msg.from_agent
                for a in users[user]["agents"]
            ),
            "Publish your profile first",
        )
        if msg.to[0].startswith("#"):
            msg.refs = [MEMBER + a for a in groups[msg.to[0][1:]]["members"]]
    anchor = store.tmp_dir / "verified.json"
    pins = (
        read_json_strict(anchor, error_cls=ValidationError, label="verified.json").get("keys", {})
        if anchor.exists()
        else {}
    )
    # Only a first profile announcement may provision a key.
    pub = sign(box["store_id"], msg, create_key=user not in pins and user not in users)
    check(
        pins.get(user, pub) == pub,
        "This device does not have the registered account key",
    )
    from .frontmatter import dump_frontmatter

    check(
        len(dump_frontmatter(msg.to_frontmatter(), msg.body).encode()) <= 262144,
        "Oversize signed message",
    )


def announce(box, spec=None):
    """One introduction per account per workspace, including concurrent local calls."""
    from . import mailboxes as mb
    from .sync import _sync_lock

    store = mb.open_box(box)
    check(mb.team(box) and box["me"].startswith("human@"), "Account owner required")
    owner = box["me"].split("@")[1]
    with _sync_lock(store.tmp_dir / "directory"):
        users, groups = directory(store._iter_messages())
        if spec is None:
            spec = local_profile(box)
            if users.get(owner) == spec:
                return {"delivery": "unchanged"}
            title = (
                ("新成员加入" if owner not in users else "Agent 目录更新")
                + " · "
                + owner
            )
        else:
            check(spec.get("kind") == "group", "Expected a group")
            spec = group(spec["name"], spec["members"])
            old = groups.get(spec["name"])
            check(not old or old["owner"] == owner, "Only group creator can update it")
            check(
                set(spec["members"]) <= set(targets(box, store)) | {box["me"]},
                "Unknown group member",
            )
            if old and old["members"] == spec["members"]:
                return {"delivery": "unchanged"}
            title = "群组更新 · #" + spec["name"]
        return store.send_message(
            box["me"],
            ["all@all"],
            title,
            json.dumps(spec, ensure_ascii=False, indent=2),
            refs=[DIRECTORY],
            msg_type="note",
        )
