"""Offline visible response comparison. Optional dependency: tiktoken."""

import json
from unittest.mock import patch

from agent_mail import board, hub
from tests.test_coordination import note
from tests.test_hub import DISC, REPO


def replay():
    import tiktoken

    enc = tiktoken.get_encoding("o200k_base")
    summary = "在独立的后台进程中复现工具路径缺失。显式指定绝对路径后，两次启动均通过。"

    def cost(result):
        return len(
            enc.encode(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        )

    for other in [0, 14]:
        rows = [
            note(
                i + 1,
                f"记录 {i + 1} · 另一组测试的构建结果已归档，等待独立复核。",
                key=f"build-{i}",
            )
            for i in range(other)
        ]
        rows.append(note(len(rows) + 1, summary))
        for row in rows:
            row["replies"] = {"totalCount": 0, "nodes": []}
        page = {
            "totalCount": len(rows),
            "pageInfo": {"hasNextPage": False},
            "nodes": rows,
        }
        topic = {"discussion": dict(DISC, id="D", locked=False, comments=page)}
        with patch.object(hub.GitHub, "query", return_value=topic) as query:
            full = hub.browse(REPO, "discussions", 3)
            narrow = board.dispatch(_args())
        assert query.call_count == 2
        assert narrow["matched"] == 1 and narrow["items"][0]["text"] == summary
        assert any(summary in c["text"] for c in full["comments"])
        n = len(enc.encode(summary))
        print(
            json.dumps(
                {
                    "comments": len(rows),
                    "N": n,
                    "hub": cost(full),
                    "board": cost(narrow),
                    "extra_hub": cost(full) - n,
                    "extra_board": cost(narrow) - n,
                }
            )
        )


def _args():
    from agent_mail.cli import _build_parser

    return _build_parser().parse_args(["board", REPO, "3", "--focus", "path"])


if __name__ == "__main__":
    replay()
