import unittest
import unittest.mock

from agent_mail import team
from agent_mail.store import ValidationError


class Addresses(unittest.TestCase):
    def test_resolved(self):
        for s in ["cc@alice", "cc@bob", "my-agent_7@alice", "rtl@de-2"]:
            self.assertTrue(team.address(s))
        for s in [
            "cc",
            "@alice",
            "cc@all",
            "all@alice",
            "foo:cc",
            "foo@@alice",
            "x@../",
            "a@b#x",
            "a@a--a",
            "x@a\nb",
        ]:
            self.assertFalse(team.address(s))
        self.assertFalse(team.includes("cc@bob", "cc@alice", []))
        self.assertFalse(team.includes("agy@alice", "cc@alice", []))

    def test_broadcasts(self):
        names = ["cc@alice", "human@alice", "cc@bob", "human@bob"]
        for address, indices in [
            ("all@all", [0, 1, 2, 3]),
            ("human@all", [1, 3]),
            ("agents@all", [0, 2]),
            ("all@alice", [0, 1]),
            ("#design", [2]),
        ]:
            self.assertEqual(
                [
                    i
                    for i, n in enumerate(names)
                    if team.includes(address, n, ["amail:member:cc@bob"])
                ],
                indices,
            )
        self.assertFalse(team.includes("all@all", "cc", []))


class LocalMount(unittest.TestCase):
    def setUp(self):
        import os
        import tempfile
        from unittest.mock import patch

        from agent_mail import mailboxes as mb

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(
            os.environ, HOME=os.path.realpath(temp.name), AGENT_MAIL_HOME=""
        )
        env.start()
        self.addCleanup(env.stop)
        self.mb = mb
        for i, alias in enumerate(("work", "personal")):
            mb.bind(alias, "owner/" + alias, i + 1, "human@alice", [])

    def test_independent_mounts(self):
        box = team.configure("work", "rtl-bot", "custom", ["RTL"])
        self.assertIn("rtl-bot@alice", self.mb.senders(box))
        self.assertNotIn("rtl-bot@alice", self.mb.senders(self.mb.get("personal")))
        box = team.configure("work", "rtl-bot", "mcp", enabled=False)
        self.assertNotIn("rtl-bot@alice", self.mb.senders(box))
        with self.assertRaises(ValidationError):
            team.configure("work", "all", "custom")
        with self.assertRaises(ValidationError):
            self.mb.validate_members("human@alice", ["cc@bob"], ["cc@bob"])


class Integration(unittest.TestCase):
    def setUp(self):
        window = unittest.mock.patch("agent_mail.publish.WINDOW", 0)
        window.start()
        self.addCleanup(window.stop)
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from agent_mail import mailboxes as mb
        from agent_mail import team_client
        from agent_mail.exchange import Exchange

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.mb, self.client = mb, team_client
        self.repo = self.root / "empty.git"
        subprocess.check_call(["git", "init", "--bare", "-q", str(self.repo)])
        prev = Exchange.__init__

        def local(ex, *args):
            prev(ex, *args)
            ex.url = str(self.repo)

        for change in [
            patch.dict(os.environ, HOME=str(self.root / "one"), AGENT_MAIL_HOME=""),
            patch.object(Exchange, "__init__", local),
            patch("agent_mail.exchange.private"),
            patch.object(team_client, "github_user", return_value="alice"),
        ]:
            change.start()
            self.addCleanup(change.stop)
        self.result = team_client.mount(
            "one",
            "org/sample",
            "120",
            "alice",
            create=True,
            agents=[{"name": "bot", "type": "custom"}],
            local=["bot"],
        )
        self.box = mb.get("one")
        self.store = mb.open_box(self.box)

    def test_offline_then_background_sync(self):
        import os
        from unittest.mock import patch

        from agent_mail.exchange import Exchange

        with patch.object(Exchange, "head", side_effect=ValidationError("offline")):
            m = self.store.send_message("bot@alice", "all@all", "hello", "test")
        self.assertEqual(m["delivery"], "pending")
        with self.assertRaises(ValidationError):
            self.client.register(self.box, "bot", "custom", [], enabled=False)
        self.assertEqual(self.client.refresh("one")["published"], 1)
        self.assertEqual(self.client.refresh("one")["published"], 0)
        with patch.dict(os.environ, HOME=str(self.root / "two")):
            result = self.client.mount(
                "two", "org/sample", "120", "alice", self.box["store_id"], observe=True
            )
            self.assertEqual(result["sync"]["received"], 2)
            second = self.mb.open_box(self.mb.get("two"))
            self.assertEqual(second.list_inbox("human@alice")[0]["id"], m["id"])
            with self.assertRaises(ValidationError):
                second.send_message("human@alice", "all@all", "no", "no")
        self.store.send_message("bot@alice", "all@all", "hello2", "body")
        with patch.dict(os.environ, HOME=str(self.root / "two")):
            self.assertEqual(self.client.refresh("two")["received"], 1)
            self.assertEqual(self.client.refresh("two")["received"], 0)

    def test_discover_does_not_mount_or_publish(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch

        from agent_mail.mailbox_api import request
        from agent_mail.store import MailStore

        with patch.dict(os.environ, HOME=str(self.root / "visitor")):
            server = SimpleNamespace(store=MailStore())

            def post(action, **kw):
                return request(server, dict(action=action, **kw), "POST")

            found = post("discover", repository="https://github.com/org/sample.git")
            self.assertEqual(
                found,
                {
                    "username": "alice",
                    "repository": "org/sample",
                    "repository_id": "120",
                    "store_id": self.box["store_id"],
                },
            )
            self.assertEqual(self.mb.entries(), {})
            for bad in (
                "https://other.org/repo/test",
                "org/sample?secret",
                "org/sample/../../other",
            ):
                with self.assertRaises(ValidationError):
                    post("discover", repository=bad)
            result = post("mount", alias="visitor", observe=True, **found)
            self.assertTrue(result["observe"])
            self.assertIsNone(result["introduction"])
            self.assertEqual(result["sync"]["published"], 0)
            for state in (False, True):
                reply = post("autosync", store_id=found["store_id"], enabled=state)
                self.assertEqual(reply, {"autosync": state})
                self.assertEqual(self.mb.get("visitor")["autosync"], state)
            with self.assertRaises(ValidationError):
                post(
                    "register-agent",
                    store_id=found["store_id"],
                    name="extra",
                    adapter="custom",
                )

    def test_remount_recovers_outbox_and_preserves_initial_identity(self):
        from unittest.mock import patch

        from agent_mail.exchange import Exchange

        with patch.object(Exchange, "head", side_effect=ValidationError("offline")):
            queued = self.store.send_message(
                "bot@alice", "all@all", "notice", "pending"
            )
        self.assertEqual(queued["delivery"], "pending")
        old = self.mb.update("one", enabled=False)

        def remount():
            return self.client.mount(
                "one", "org/sample", "120", "alice", self.box["store_id"]
            )

        with (
            patch(
                "agent_mail.team_signing.account_key",
                side_effect=ValidationError("broken key"),
            ),
            self.assertRaises(ValidationError),
        ):
            remount()
        self.assertEqual(self.mb.entries()["one"], old)
        self.assertEqual(remount()["delivery"], "unchanged")
        self.assertEqual(self.mb.get("one")["local_agents"], ["bot@alice"])
        self.assertEqual(self.client.refresh("one")["published"], 1)
        self.assertEqual(self.client.refresh("one")["published"], 0)

    def test_retry_failed_first_join_and_load_existing_names(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, HOME=str(self.root / "new")):
            with self.assertRaises(ValidationError):
                self.client.mount(
                    "new",
                    "org/sample",
                    "120",
                    "alice",
                    self.box["store_id"],
                    local=["bad"],
                )
            self.assertFalse(self.mb.entries()["new"]["enabled"])
            result = self.client.mount(
                "new", "org/sample", "120", "alice", self.box["store_id"], local=["bot"]
            )
            self.assertTrue(result["observe"])
            self.assertEqual(self.mb.get("new")["local_agents"], ["bot@alice"])
            self.assertEqual(
                len(list(self.mb.open_box(self.mb.get("new"))._iter_messages())), 1
            )

    def test_stale_group_snapshot_is_valid_only_as_a_whole(self):
        from unittest.mock import patch

        from agent_mail.team_signing import sign

        initial = ["human@alice", "bot@alice"]
        team.announce(self.box, team.group("review", initial))
        snapshot = team.directory(self.store._iter_messages())
        team.announce(self.box, team.group("review", ["human@alice"]))
        with patch.object(team, "directory", return_value=snapshot):
            result = self.store.send_message(
                "human@alice", "#review", "Hello", "offline"
            )
        self.assertEqual(result["delivery"], "verified")
        messages = list(self.store._iter_messages())
        msg = next(m for m in messages if m.id == result["id"])
        msg.refs = [team.MEMBER + "bot@alice"]
        sign(self.box["store_id"], msg)
        with self.assertRaises(ValidationError):
            team.verify_messages(self.box, messages, {})

    def test_aggregate_resolves_each_owner_and_filters_qualified_addresses(self):
        import json
        import subprocess
        from pathlib import Path

        from agent_mail.store import MailStore

        internal = MailStore()
        internal.init()
        origin = internal.send_message("agy", "all", "internal", "local")
        published = self.store.send_message("bot@alice", "all@all", "hello", "team")

        def query(identity):
            tool = Path(__file__).resolve().parents[1] / "bin" / "amail"
            rows = json.loads(
                subprocess.check_output(
                    [str(tool), "--mailbox", "all", "inbox", "--as", identity, "--json"]
                )
            )
            return {(r["mailbox"], r["id"]) for r in rows}

        self.assertEqual(
            query("human"), {("internal", origin["id"]), ("one", published["id"])}
        )
        self.assertEqual(query("human@alice"), {("one", published["id"])})
        self.assertEqual(query("bot@alice"), {("one", self.result["introduction"])})

    def test_validation(self):
        import copy

        from agent_mail.team_signing import verify

        msgs = list(self.store._iter_messages())
        self.assertEqual(len(msgs), 1)
        intro = msgs[0]
        verify(self.box["store_id"], intro)
        for attr, value in [
            ("body", "forged"),
            ("to", ["human@all"]),
            ("from_agent", "human@other"),
            ("subject", "other"),
            ("target_session", "evil"),
            ("id", "X" * 26),
        ]:
            forged = copy.deepcopy(intro)
            setattr(forged, attr, value)
            with self.assertRaises(ValidationError):
                verify(self.box["store_id"], forged)
        with self.assertRaises(ValidationError):
            verify("X" * 26, intro)
        with self.assertRaises(ValidationError):
            team.verify_messages(self.box, msgs, {"alice": "another key"})

    def test_ui(self):
        from types import SimpleNamespace

        from agent_mail.mailbox_api import request
        from agent_mail.store import MailStore

        server = SimpleNamespace(store=MailStore())

        def post(action, **fields):
            return request(
                server,
                dict(action=action, store_id=self.box["store_id"], **fields),
                "POST",
            )

        self.assertIn("bot@alice", request(server, {}, "GET")["boxes"][0]["identities"])
        with self.assertRaises(ValidationError):
            post(
                "send",
                identity="bot@alice",
                from_agent="human@alice",
                to="all@all",
                subject="oops",
                body="oops",
            )
        with self.assertRaises(ValidationError):
            post("register-agent", identity="bot@alice", name="bot", adapter="cli")
        self.assertEqual(
            post("register-agent", name="x", adapter="mcp")["delivery"], "verified"
        )
        self.assertEqual(
            post("group", name="new", members=["x@alice"])["delivery"], "verified"
        )
        sent = post(
            "send",
            identity="x@alice",
            from_agent="x@alice",
            to="all@all",
            subject="test",
            body="ok",
        )
        self.assertEqual(sent["delivery"], "verified")
        self.assertEqual(
            post("list", identity="bot@alice", view="inbox")["messages"][0]["id"],
            sent["id"],
        )
