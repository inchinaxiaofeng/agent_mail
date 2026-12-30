from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from agent_mail import cli, suite
from agent_mail.store import ValidationError


class TestToolkitSuite(unittest.TestCase):
    def test_check_status_with_injected_probes(self) -> None:
        data = suite.check_status(
            which_fn=lambda name: f"/usr/local/bin/{name}" if name in ("amail", "amail-web") else None,
            port_open_fn=lambda host, port: port == 8765,
            path_exists_fn=lambda p: False,
            ppt_mounted_fn=lambda: False,
        )
        self.assertEqual(data["model"], "independent-repos")
        by_id = {t["id"]: t for t in data["tools"]}
        self.assertEqual(
            set(by_id.keys()),
            {"agent_mail", "glass-island", "clawd-studio-kit", "relay", "ppt-squad"},
        )
        self.assertTrue(by_id["agent_mail"]["installed"])
        self.assertTrue(by_id["agent_mail"]["reachable"])
        self.assertFalse(by_id["glass-island"]["installed"])
        self.assertFalse(by_id["clawd-studio-kit"]["reachable"])
        self.assertFalse(by_id["ppt-squad"]["installed"])

    def test_cli_suite_status_json(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli.main(["suite", "status", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("suite_version", parsed)
        self.assertEqual(len(parsed["tools"]), 5)

    def test_cli_suite_install_dry_run(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli.main(["suite", "install", "agent_mail", "glass-island", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["dry_run"])
        self.assertEqual([s["id"] for s in parsed["steps"]], ["agent_mail", "glass-island"])
        self.assertEqual(parsed["steps"][0]["status"], "planned")
        self.assertEqual(parsed["steps"][1]["status"], "manual")

    def test_plan_install_unknown_tool_raises(self) -> None:
        with self.assertRaises(ValidationError):
            suite.plan_install(["nonexistent-tool"], dry_run=True)


if __name__ == "__main__":
    unittest.main()
