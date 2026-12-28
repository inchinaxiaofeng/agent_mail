"""A single Issue and two explicitly linked runs. No writes or untrusted URLs."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from agent_mail import cli, comparison, hub
from agent_mail.store import ValidationError
from tests.test_hub import ENV, REPO, SHA


class Compare(unittest.TestCase):
    def setUp(self):
        self.changes = False
        self.data = {"issue": {"id": "I", "number": 1, "body": "## 验收标准\nretry once"}}
        self.runs = {}
        for n in (2, 3):
            head = str(n) * 40
            self.data["p" + str(n)] = {
                "number": n,
                "headRefOid": head,
                "baseRefOid": SHA,
                "state": "OPEN",
                "isDraft": False,
                "closingIssuesReferences": {"nodes": [{"id": "I"}]},
            }
            self.runs[n] = {
                "id": 10 + n,
                "head_sha": head,
                "event": "pull_request",
                "status": "completed",
                "conclusion": "success",
                "workflow_id": 4,
                "repository": {"full_name": REPO},
                "pull_requests": [{"number": n, "base": {"sha": SHA}, "head": {"sha": head}}],
            }
        self.calls = []

        def get(path, token, payload=None, **kw):
            self.assertFalse(kw.get("writing"))
            self.calls.append(path)
            if path == "graphql":
                self.assertNotIn("mutation", payload["query"])
                data = {"nameWithOwner": REPO, **self.data}
                if self.changes and len(self.calls) > 1:
                    data["p2"] = None
                return {"data": {"repository": data}}
            self.assertIn(path, ["repos/" + REPO + "/actions/runs/" + str(r) for r in (12, 13)])
            return self.runs[int(path[-1])]

        for stub in (patch.dict(os.environ, ENV), patch.object(hub, "request", side_effect=get)):
            stub.start()
            self.addCleanup(stub.stop)

    def states(self, rows=("2:12:88", "3:13:91")):
        return [r["check"] for r in comparison.compare(REPO, 1, SHA, 4, 100, rows)["items"]]

    def test_cli(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(
                [
                    "compare",
                    REPO,
                    "1",
                    "--base",
                    SHA,
                    "--workflow",
                    "4",
                    "--budget",
                    "100",
                    "--candidate",
                    "2:12:88",
                    "--candidate",
                    "3:13:100",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [r["check"] for r in json.loads(out.getvalue())["items"]], ["passed", "passed"]
        )
        self.assertEqual(len(self.calls), 4)

    def test_unlinked_budget_and_foreign(self):
        self.data["p2"]["closingIssuesReferences"]["nodes"] = []
        self.assertEqual(self.states(("2:12:10", "3:13:101")), ["issue-unverified", "over-budget"])
        self.assertEqual(self.calls, ["graphql", "graphql"])
        self.runs[3]["repository"]["full_name"] = "wrong/repo"
        with self.assertRaises(ValidationError):
            self.states()

    def test_stale_red_and_pending(self):
        self.runs[2]["head_sha"] = "0" * 40
        self.runs[3]["conclusion"] = "failure"
        self.assertEqual(self.states(), ["head-changed", "not-passed"])
        self.data["p2"]["baseRefOid"] = "0" * 40
        self.runs[3]["status"] = "queued"
        self.assertEqual(self.states(), ["base-changed", "pending"])
        self.data["p2"]["baseRefOid"] = SHA
        self.runs[2]["workflow_id"] = 7
        self.runs[3]["pull_requests"] = []
        self.assertEqual(self.states(), ["wrong-workflow", "unverified-link"])

    def test_drift_and_invalid(self):
        for rows in (["2:12:1"], ["2:12:1", "3:12:2"], ["2:12:1", "/bad:13:1"]):
            with self.assertRaises(ValidationError):
                self.states(rows)
        self.assertFalse(self.calls)
        self.changes = True
        with self.assertRaises(ValidationError):
            self.states()
