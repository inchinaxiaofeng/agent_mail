from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.cli import main as cli_main
from agent_mail.mcp_server import AgentMailMCPServer
from agent_mail.search import SearchIndex, parse_search_query
from agent_mail.store import MailStore
from agent_mail.web import create_server


class TestSearchParserAndIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mail_home"
        self.store = MailStore(home=self.home, node="win-test")
        self.store.init()
        self.index = SearchIndex(self.store)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_parse_search_query_operators_and_phrases(self) -> None:
        now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        pq = parse_search_query(
            'with:cc from:human is:unreplied has:files after:7d "git fetch failed" 权限 https://example.com:8766',
            now=now,
        )
        self.assertEqual(pq.with_agents, ["cc"])
        self.assertEqual(pq.from_agents, ["human"])
        self.assertEqual(pq.states, ["unreplied"])
        self.assertEqual(pq.has_flags, ["files"])
        self.assertEqual(pq.after, now - timedelta(days=7))
        self.assertEqual(pq.phrases, ["git fetch failed"])
        self.assertEqual(pq.terms, ["权限", "https://example.com:8766"])

    def test_incremental_sync_never_reparses_old_files_and_recovers_corruption(self) -> None:
        self.store.send_message("human", ["cc"], "Ts异常测试", "看下现在ts的异常做到哪一步了", msg_type="question")
        self.store.send_message("cc", ["human"], "进度汇报", "已经定位到权限配置异常", msg_type="status")

        orig_load = self.store._load_message_file
        load_calls: list[str] = []

        def tracked_load(path: Path):
            load_calls.append(path.name)
            return orig_load(path)

        with patch.object(self.store, "_load_message_file", side_effect=tracked_load):
            first = self.index.sync()
            self.assertEqual(first["indexed"], 2)
            self.assertEqual(len(load_calls), 2)

            # Second sync reads 0 .md files!
            second = self.index.sync()
            self.assertEqual(second["indexed"], 0)
            self.assertEqual(len(load_calls), 2)

            # Adding 1 new message only parses the 1 new file!
            self.store.send_message("agy", ["human"], "新消息", "增量索引测试")
            third = self.index.sync()
            self.assertEqual(third["indexed"], 1)
            self.assertEqual(len(load_calls), 3)

        # Corrupting the disposable cache auto-rebuilds transparently
        self.index.db_path.write_bytes(b"not a valid sqlite database")
        rebuilt = self.index.sync()
        self.assertEqual(rebuilt["total"], 3)

    def test_cjk_ngrams_mixed_boundaries_and_cross_field_and(self) -> None:
        m1 = self.store.send_message(
            "human@liusenfan",
            ["agy@inchinaxiaofeng"],
            "增加代码库可写权限",
            "本机 Git 账号没有该仓库的写入权限，请协助开启。",
            msg_type="decision",
            touched_files=["agent_mail/exchange.py"],
        )
        m2 = self.store.send_message(
            "human",
            ["cc"],
            "测试Ts异常",
            "请排查 GlassIsland 的 git fetch failed 报错",
            msg_type="question",
            expects_reply=True,
        )
        m3 = self.store.send_message(
            "codex",
            ["human"],
            "普通状态",
            "outputs 目录无异常，没有代码改动",
            msg_type="status",
        )

        # 2-char CJK inside long CJK run
        res = self.index.search("human", q="权限")
        self.assertEqual([m["id"] for m in res["messages"]], [m1["id"]])
        self.assertIn("权限", res["messages"][0]["match_snippet"])

        # 1-char CJK match (both middle and trailing)
        res_one = self.index.search("human", q="写")
        self.assertEqual([m["id"] for m in res_one["messages"]], [m1["id"]])

        # Mixed CJK + ASCII boundary ("ts" inside "测试Ts异常") without matching "outputs"
        res_ts = self.index.search("human", q="ts 异常")
        self.assertEqual([m["id"] for m in res_ts["messages"]], [m2["id"]])

        # CamelCase split ("island" inside "GlassIsland") & quoted phrase
        res_phrase = self.index.search("human", q='island "git fetch failed"')
        self.assertEqual([m["id"] for m in res_phrase["messages"]], [m2["id"]])

        # Mid-word ASCII in participant metadata ("xiaofeng" -> "agy@inchinaxiaofeng") + body CJK
        res_cross = self.index.search("human", q="xiaofeng 仓库")
        self.assertEqual([m["id"] for m in res_cross["messages"]], [m1["id"]])

        # Structured with: + has:files + has:code
        res_with = self.index.search("human", q="with:xiaofeng has:files")
        self.assertEqual([m["id"] for m in res_with["messages"]], [m1["id"]])
        res_code = self.index.search("human", q="has:code")
        self.assertEqual([m["id"] for m in res_code["messages"]], [m1["id"]])

        # is:unreplied matches outgoing question sent by human with no reply yet
        res_unreplied = self.index.search("human", q="is:unreplied")
        self.assertEqual([m["id"] for m in res_unreplied["messages"]], [m2["id"]])

        # is:pending reads tmp/outbox.json
        (self.store.tmp_dir / "outbox.json").write_text(
            json.dumps({m3["id"]: {"queued": True}}), encoding="utf-8"
        )
        res_pending = self.index.search("human", q="is:pending")
        self.assertEqual([m["id"] for m in res_pending["messages"]], [m3["id"]])

        # is:archived inside view="all" surfaces archived mail explicitly
        self.store.mark_messages("human", [m3["id"]], read=True, archive=True)
        res_all = self.index.search("human", view="all")
        self.assertNotIn(m3["id"], [m["id"] for m in res_all["messages"]])
        res_arch = self.index.search("human", view="all", q="is:archived")
        self.assertEqual([m["id"] for m in res_arch["messages"]], [m3["id"]])

    def test_thread_grouping_matched_msg_id_and_pagination(self) -> None:
        # Thread 1: root mentions "数据库死锁", later reply does not
        t1_root = self.store.send_message(
            "human", ["cc"], "性能排查", "线上出现数据库死锁，请优先看日志", msg_type="question"
        )
        t1_reply = self.store.send_message(
            "cc", ["human"], "Re: 性能排查", "收到，正在排查中", reply_to=t1_root["id"], msg_type="status"
        )
        # Thread 2 & 3
        self.store.send_message("agy", ["human"], "线程二", "普通同步记录")
        self.store.send_message("codex", ["human"], "线程三", "另一条记录")

        # Thread-grouped search finds Thread 1 and points matched_msg_id to t1_root (not latest t1_reply!)
        hit = self.index.search("human", view="all", q="死锁", group_threads=True)
        self.assertEqual(hit["total"], 1)
        row = hit["messages"][0]
        self.assertEqual(row["thread_id"], t1_root["thread_id"])
        self.assertEqual(row["id"], t1_reply["id"])
        self.assertEqual(row["matched_msg_id"], t1_root["id"])
        self.assertEqual(row["matched_from"], "human")
        self.assertIn("死锁", row["match_snippet"])
        self.assertEqual(row["reply_count"], 2)

        # Pagination across all 3 threads
        page1 = self.index.search("human", view="all", group_threads=True, limit=2, offset=0)
        self.assertEqual(page1["total"], 3)
        self.assertEqual(len(page1["messages"]), 2)
        self.assertTrue(page1["has_more"])

        page2 = self.index.search("human", view="all", group_threads=True, limit=2, offset=2)
        self.assertEqual(page2["total"], 3)
        self.assertEqual(len(page2["messages"]), 1)
        self.assertFalse(page2["has_more"])


class TestSearchHttpCliMcp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mail_home"
        self.server = create_server(
            home=self.home, host="127.0.0.1", port=0, node="win-test", quiet=True
        )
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

    def test_http_etag_304_and_invalidation(self) -> None:
        self.server.store.send_message("human", ["cc"], "搜索验证", "测试 ETag 缓存与分组分页")
        query = urlencode({"agent": "human", "view": "all", "group_threads": "true", "limit": 10, "q": "缓存"})
        st1, h1, b1 = self._raw_get(f"/api/messages?{query}")
        self.assertEqual(st1, 200)
        etag = h1.get("ETag")
        self.assertTrue(etag)
        payload = json.loads(b1.decode("utf-8"))
        self.assertEqual(payload["total"], 1)
        self.assertTrue(payload["group_threads"])

        # Re-request with If-None-Match -> 304 Not Modified and empty body!
        st2, h2, b2 = self._raw_get(f"/api/messages?{query}", headers={"If-None-Match": etag})
        self.assertEqual(st2, 304)
        self.assertEqual(b2, b"")
        self.assertEqual(h2.get("ETag"), etag)

        # Sending a new message invalidates ETag immediately -> 200 OK with new ETag
        self.server.store.send_message("cc", ["human"], "新缓存消息", "缓存命中第二条")
        st3, h3, b3 = self._raw_get(f"/api/messages?{query}", headers={"If-None-Match": etag})
        self.assertEqual(st3, 200)
        self.assertNotEqual(h3.get("ETag"), etag)
        self.assertEqual(json.loads(b3.decode("utf-8"))["total"], 2)

    def test_cli_search_and_mcp_mail_search(self) -> None:
        m = self.server.store.send_message(
            "human", ["codex"], "索引测试", "命令行和 MCP 共享同一引擎", msg_type="handoff"
        )

        # MCP mail_search
        mcp = AgentMailMCPServer(self.server.store, default_agent="codex")
        mcp_res = mcp._dispatch_request(
            "tools/call",
            {"name": "mail_search", "arguments": {"q": "with:human 引擎", "group_threads": True}},
        )
        self.assertFalse(mcp_res["isError"])
        data = json.loads(mcp_res["content"][0]["text"])
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["messages"][0]["matched_msg_id"], m["id"])

        # CLI amail search --json
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                ["--home", str(self.home), "--json", "search", "with:codex 引擎", "--group-threads"]
            )
        self.assertEqual(rc, 0)
        cli_data = json.loads(buf.getvalue())
        self.assertEqual(cli_data["total"], 1)
        self.assertEqual(cli_data["messages"][0]["id"], m["id"])


if __name__ == "__main__":
    unittest.main()
