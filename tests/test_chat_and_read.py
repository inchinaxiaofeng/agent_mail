from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.chat import get_chat_timeline, list_chat_contacts, person_key_for
from agent_mail.search import SearchIndex
from agent_mail.store import MailStore
from agent_mail.web import create_server


class TestReadStateAndChat(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mail_home"
        self.store = MailStore(home=self.home, node="win-test")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_bidirectional_read_unread_and_auto_read_replied(self) -> None:
        m1 = self.store.send_message("cc", ["human"], "进度问题", "请确认是否合并", msg_type="question")
        time.sleep(0.002)
        # Initially unread
        idx = SearchIndex(self.store)
        r0 = idx.search("human", view="all", auto_read_replied=True)
        self.assertFalse(r0["messages"][0]["is_read"])

        # Mark read -> becomes read
        self.store.mark_messages("human", [m1["id"]], read=True)
        r1 = idx.search("human", view="all", auto_read_replied=True)
        self.assertTrue(r1["messages"][0]["is_read"])

        # Toggle back to unread -> becomes unread!
        self.store.mark_messages("human", [m1["id"]], read=False)
        r2 = idx.search("human", view="all", auto_read_replied=True)
        self.assertFalse(r2["messages"][0]["is_read"])

        # Clear override by replying? No, explicit unread override persists until marked read,
        # whereas a fresh replied message auto-becomes read when auto_read_replied=True!
        m2 = self.store.send_message("agy", ["human"], "审查请求", "帮我看看这里", msg_type="question")
        time.sleep(0.002)
        self.store.send_message("human", ["agy"], "Re: 审查请求", "已处理", reply_to=m2["id"], msg_type="decision")

        # Legacy mode (auto_read_replied=False) preserves unread cursor
        r_legacy = idx.search("human", view="all", auto_read_replied=False)
        m2_legacy = next(x for x in r_legacy["messages"] if x["id"] == m2["id"])
        self.assertFalse(m2_legacy["is_read"])

        # Auto-read replied mode treats replied message as read
        r_auto = idx.search("human", view="all", auto_read_replied=True)
        m2_auto = next(x for x in r_auto["messages"] if x["id"] == m2["id"])
        self.assertTrue(m2_auto["is_read"])

        # Manual toggle back to unread overrides auto_read_replied too!
        self.store.mark_messages("human", [m2["id"]], read=False)
        r_override = idx.search("human", view="all", auto_read_replied=True)
        m2_over = next(x for x in r_override["messages"] if x["id"] == m2["id"])
        self.assertFalse(m2_over["is_read"])

    def test_person_grouped_team_chat_aggregation_and_pagination(self) -> None:
        self.assertEqual(person_key_for("agy@inchinaxiaofeng"), "inchinaxiaofeng")
        self.assertEqual(person_key_for("codex@inchinaxiaofeng"), "inchinaxiaofeng")
        self.assertEqual(person_key_for("cc#sess1"), "cc")
        self.assertIsNone(person_key_for("all"))
        self.assertIsNone(person_key_for("#team"))

        # Two different agents under @inchinaxiaofeng talking with human@liusenfan & cc@liusenfan
        m1 = self.store.send_message(
            "agy@inchinaxiaofeng", ["human@liusenfan"], "权限申请", "请提供账号名", msg_type="question"
        )
        time.sleep(0.002)
        m2 = self.store.send_message(
            "cc@liusenfan", ["agy@inchinaxiaofeng"], "Re: 权限申请", "账号是 liusenfan", reply_to=m1["id"], msg_type="status"
        )
        time.sleep(0.002)
        m3 = self.store.send_message(
            "codex@inchinaxiaofeng", ["human@liusenfan"], "PPT 联测", "最新分支已推送", msg_type="note"
        )
        time.sleep(0.002)
        m4 = self.store.send_message(
            "human@liusenfan", ["codex@inchinaxiaofeng"], "Re: PPT 联测", "收到马上看", reply_to=m3["id"], msg_type="note"
        )
        time.sleep(0.002)
        m5 = self.store.send_message(
            "codex@inchinaxiaofeng", ["human@liusenfan"], "Re: PPT 联测", "顺便看下日志", reply_to=m4["id"], msg_type="question"
        )

        my_ids = ["human@liusenfan", "cc@liusenfan"]
        contacts = list_chat_contacts(
            self.store,
            "human@liusenfan",
            my_identities=my_ids,
            roster_peers=["human@inchinaxiaofeng", "agy@inchinaxiaofeng", "codex@inchinaxiaofeng"],
            auto_read_replied=True,
        )
        # Merged into ONE single contact: inchinaxiaofeng!
        self.assertEqual(len(contacts), 1)
        c = contacts[0]
        self.assertEqual(c["person_key"], "inchinaxiaofeng")
        self.assertEqual(c["display_name"], "inchinaxiaofeng")
        self.assertEqual(c["default_target"], "codex@inchinaxiaofeng")
        self.assertIn("agy@inchinaxiaofeng", c["agents"])
        self.assertIn("codex@inchinaxiaofeng", c["agents"])
        self.assertIn("human@inchinaxiaofeng", c["agents"])
        # m1 was replied by cc@liusenfan (my agent!) and m3 was replied by human@liusenfan -> only m5 is unread!
        self.assertEqual(c["unread_count"], 1)

        # Paginated timeline (limit=2) without marking read
        page1 = get_chat_timeline(
            self.store, "human@liusenfan", "inchinaxiaofeng", my_identities=my_ids, limit=2, mark_read=False
        )
        self.assertEqual(page1["total"], 5)
        self.assertTrue(page1["has_more_older"])
        self.assertEqual([m["id"] for m in page1["messages"]], [m4["id"], m5["id"]])
        self.assertEqual(page1["messages"][0]["side"], "me")
        self.assertEqual(page1["messages"][1]["side"], "peer")
        self.assertFalse(page1["messages"][1]["is_read"])

        # Load older page using before_id
        page2 = get_chat_timeline(
            self.store,
            "human@liusenfan",
            "inchinaxiaofeng",
            my_identities=my_ids,
            limit=2,
            before_id=page1["oldest_id"],
            mark_read=False,
        )
        self.assertEqual([m["id"] for m in page2["messages"]], [m2["id"], m3["id"]])
        self.assertTrue(page2["has_more_older"])

        # Opening chat with mark_read=True clears unread_count to 0
        opened = get_chat_timeline(
            self.store, "human@liusenfan", "inchinaxiaofeng", my_identities=my_ids, limit=40, mark_read=True
        )
        self.assertEqual(opened["unread_count"], 0)
        m1_row = next(m for m in opened["messages"] if m["id"] == m1["id"])
        self.assertTrue(m1_row["is_read"])
        self.assertTrue(m1_row["replied_by_agent"])

    def test_people_first_contact_mapping_and_all_group_chat(self) -> None:
        # 1) Direct 1-on-1 with cc
        d1 = self.store.send_message("human", ["cc"], "私聊话题", "你好 cc")
        time.sleep(0.002)
        # 2) Other peer-to-peer (agy <-> codex, neither is human)
        p1 = self.store.send_message("agy", ["codex"], "后台交接", "Wave 1 交给你")
        time.sleep(0.002)
        p2 = self.store.send_message("codex", ["agy"], "Re: 后台交接", "收到 Wave 1", reply_to=p1["id"])
        time.sleep(0.002)
        # 3) @all broadcast from agy + reply -> appears in agy's chat AND in dedicated @all group page!
        b1 = self.store.send_message("agy", ["all"], "版本发布", "v1.8.0 已就绪")
        time.sleep(0.002)
        b2 = self.store.send_message("cc", ["agy"], "Re: 版本发布", "收到更新", reply_to=b1["id"])
        time.sleep(0.002)
        # 4) Multi-party thread from human to [agy, codex, cc] -> appears under each contact AND in temp group!
        g1 = self.store.send_message("human", ["agy", "codex", "cc"], "三方联调", "请大家依次报到")

        direct_rooms = list_chat_contacts(self.store, "human", mode="direct")
        group_rooms = list_chat_contacts(self.store, "human", mode="groups")

        # Left contact list has ONLY real people (agy, cc, codex) — zero A <-> B pairs!
        self.assertEqual({r["person_key"] for r in direct_rooms}, {"agy", "cc", "codex"})
        self.assertTrue(all(r["kind"] == "direct" for r in direct_rooms))

        by_key = {r["person_key"]: r for r in direct_rooms}
        # agy sent b1 (@all -> human) and received g1 from human -> 2 with_me; plus 3 other_only (p1, p2, b2)
        self.assertEqual(by_key["agy"]["message_count"], 2)
        self.assertEqual(by_key["agy"]["other_count"], 3)
        # cc received d1 & g1 from human -> 2 with_me; plus 1 other_only (b2 cc->agy)
        self.assertEqual(by_key["cc"]["message_count"], 2)
        self.assertEqual(by_key["cc"]["other_count"], 1)
        # codex received g1 from human -> 1 with_me; plus 2 other_only (p1, p2)
        self.assertEqual(by_key["codex"]["message_count"], 1)
        self.assertEqual(by_key["codex"]["other_count"], 2)

        # Default scope='me' inside agy's window shows ONLY messages between agy and human (b1, g1)
        agy_me = get_chat_timeline(self.store, "human", "agy", scope="me")
        self.assertEqual([m["id"] for m in agy_me["messages"]], [b1["id"], g1["id"]])
        self.assertEqual(agy_me["other_count"], 3)
        self.assertTrue(agy_me["messages"][0]["is_broadcast"])

        # Switching to scope='all' inside agy's window reveals agy's full history including agy<->codex & b2!
        agy_all = get_chat_timeline(self.store, "human", "agy", scope="all")
        self.assertEqual([m["id"] for m in agy_all["messages"]], [p1["id"], p2["id"], b1["id"], b2["id"], g1["id"]])
        self.assertTrue(agy_all["messages"][0]["is_other_peer"])
        self.assertFalse(agy_all["messages"][2]["is_other_peer"])

        # Dedicated groups page has pinned 'group:all' + temp groups for b1 thread & g1 thread
        group_keys = {r["person_key"]: r["message_count"] for r in group_rooms}
        self.assertEqual(group_keys.get("group:all"), 2)
        self.assertEqual(group_keys.get(f"thread:{b1['thread_id']}"), 2)
        self.assertEqual(group_keys.get(f"thread:{g1['thread_id']}"), 1)

        all_tl = get_chat_timeline(self.store, "human", "group:all", mark_read=True)
        self.assertEqual([m["id"] for m in all_tl["messages"]], [b1["id"], b2["id"]])
        self.assertEqual(all_tl["unread_count"], 0)
        self.assertIn("all", all_tl["agents"])


class TestChatHttpEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mail_home"
        self.server = create_server(home=self.home, host="127.0.0.1", port=0, node="win-test", quiet=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[0], self.server.server_address[1]
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmpdir.cleanup()

    def _raw_get(self, path: str, headers: dict[str, str] | None = None):
        req = Request(f"{self.base_url}{path}", headers=headers or {}, method="GET")
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except HTTPError as err:
            try:
                return err.code, dict(err.headers.items()), err.read()
            finally:
                err.close()

    def test_chat_http_contacts_etag_and_messages_mark_read(self) -> None:
        m = self.server.store.send_message("cc", ["human"], "联调", "聊天窗口联调测试")
        qs = urlencode({"agent": "human", "auto_read_replied": "true"})
        st1, h1, b1 = self._raw_get(f"/api/chat/contacts?{qs}")
        self.assertEqual(st1, 200)
        etag = h1.get("ETag")
        self.assertTrue(etag)
        contacts = json.loads(b1.decode("utf-8"))["contacts"]
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0]["person_key"], "cc")
        self.assertEqual(contacts[0]["unread_count"], 1)

        # 304 when unchanged
        st304, _, b304 = self._raw_get(f"/api/chat/contacts?{qs}", headers={"If-None-Match": etag})
        self.assertEqual(st304, 304)
        self.assertEqual(b304, b"")

        # Open chat with mark_read=true -> marks read & invalidates ETag!
        mqs = urlencode({"agent": "human", "person": "cc", "mark_read": "true"})
        st_m, _, b_m = self._raw_get(f"/api/chat/messages?{mqs}")
        self.assertEqual(st_m, 200)
        chat_data = json.loads(b_m.decode("utf-8"))
        self.assertEqual(chat_data["unread_count"], 0)
        self.assertEqual(chat_data["messages"][0]["id"], m["id"])
        self.assertTrue(chat_data["messages"][0]["is_read"])

        # Contacts ETag updated and unread_count is now 0
        st2, h2, b2 = self._raw_get(f"/api/chat/contacts?{qs}", headers={"If-None-Match": etag})
        self.assertEqual(st2, 200)
        self.assertNotEqual(h2.get("ETag"), etag)
        self.assertEqual(json.loads(b2.decode("utf-8"))["contacts"][0]["unread_count"], 0)


if __name__ == "__main__":
    unittest.main()
