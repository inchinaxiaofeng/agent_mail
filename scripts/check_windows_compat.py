"""Check a trusted Windows checkout without reading mail, syncing or starting services.

Run from the repository root on Windows:
    python -I -S -B scripts/check_windows_compat.py [--client PATH]

The optional path is the root of a trusted candidate checkout. This imports
its code. A successful API check is a prerequisite for the integration tests.
"""
import argparse
from importlib.util import find_spec
import inspect
from pathlib import Path
import re
import sys


def require(condition, feature):
    if not condition:
        raise ValueError(feature)


def keyword(fn, name, value):
    spec = inspect.signature(fn)
    require(name in spec.parameters, name)
    spec.bind(None, **{name: value})


def check(client):
    root = client.resolve(strict=True)
    package = root / "agent_mail"
    init = package / "__init__.py"
    require(init.is_file() and init.resolve() == init, "checkout")
    sys.path.insert(0, str(root))
    import agent_mail

    require(Path(agent_mail.__file__).resolve() == init, "wrong checkout")
    version = agent_mail.__version__
    require(re.fullmatch(r"1\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version)
            and tuple(map(int, version.split("."))) >= (1, 1, 1), "unsupported version")
    require(agent_mail.PROTOCOL_VERSION == "0.1", "unsupported protocol")

    from agent_mail import mailboxes, team
    from agent_mail._winfiles import database
    from agent_mail.exchange import Exchange
    from agent_mail.store import ExternalStore
    from agent_mail.sync import _exclusive_lock
    from agent_mail.team_delivery import VerifiedInbox

    keyword(_exclusive_lock, "timeout", 0)
    keyword(database, "readonly", True)
    keyword(Exchange.run, "pull_only", True)
    require(team.DIRECTORY == "amail:directory:v1" and callable(team.verify_messages),
            "directory verification")
    require(callable(VerifiedInbox._verified_blob), "verified snapshot")
    inspect.signature(VerifiedInbox).bind(None)
    inspect.signature(VerifiedInbox.unchanged).bind(None, None)
    inspect.signature(ExternalStore._send_locked).bind(
        None, from_agent="", to=[], subject="", body="", msg_type="note",
        reply_to=None, expects_reply=False, ack_reply_to=False)
    runtime = find_spec("agent_mail.team_runtime") is not None
    if runtime:
        from agent_mail import team_runtime
        inspect.signature(team_runtime.owner).bind()
        inspect.signature(team_runtime.describe).bind(None, None)
    buffered = find_spec("agent_mail.publish") is not None
    if buffered or hasattr(mailboxes, "recover_intent"):
        require(buffered and runtime and callable(getattr(mailboxes, "recover_intent", None)),
                "incomplete runtime")
        from agent_mail import publish
        spec = inspect.signature(publish.finish)
        require("before_publish" in spec.parameters, "missing pre-publish guard")
        spec.bind(None, None, before_publish=lambda: None)
    else:
        require(version.startswith("1.1."), "unknown delivery interface")
    for name, module in list(sys.modules.items()):
        if name.startswith("agent_mail.") and getattr(module, "__file__", None):
            require(Path(module.__file__).resolve().is_relative_to(package), "mixed install")
    print("OK amail", version, "protocol", agent_mail.PROTOCOL_VERSION,
          "guarded buffered sender" if buffered else "legacy synchronous sender")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, default=Path(__file__).resolve().parents[1])
    try:
        check(parser.parse_args().client)
    except (AttributeError, ImportError, OSError, TypeError, ValueError) as exc:
        sys.exit(f"BLOCKED: {exc}")
