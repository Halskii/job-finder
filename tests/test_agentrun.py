"""Offline tests for agentrun.py: who may use the Run agent button, the command it runs, and start / stop."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agentrun
from errors import UserError


class FakeProc:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


class AllowedTests(unittest.TestCase):
    def test_only_this_computer_on_its_own_address(self):
        ok = [("127.0.0.1", "localhost:8765"), ("127.0.0.1", "127.0.0.1:8765"), ("::1", "[::1]:8765"), ("127.0.0.1", "localhost")]
        for client, host in ok:
            self.assertTrue(agentrun.allowed(client, host), (client, host))
        bad = [("203.0.113.9", "localhost:8765"), ("127.0.0.1", "jobs.example.com"), ("127.0.0.1", "evil.test:8765"), ("", ""), ("127.0.0.1", "")]
        for client, host in bad:
            self.assertFalse(agentrun.allowed(client, host), (client, host))

    def test_a_proxy_or_the_switch_turns_it_off(self):
        self.assertFalse(agentrun.allowed("127.0.0.1", "localhost:8765", trust_proxy=True))
        self.assertFalse(agentrun.allowed("127.0.0.1", "localhost:8765", enabled=False))


class CommandTests(unittest.TestCase):
    def test_command(self):
        self.assertEqual(agentrun.command(20)[1:], ["main.py", "apply", "--autopilot", "--limit", "20"])
        self.assertEqual(agentrun.command(None, autopilot=False)[1:], ["main.py", "apply"])
        self.assertEqual(agentrun.command(5)[0], sys.executable)

    def test_limit_is_a_sane_whole_number(self):
        for value, want in ((None, 10), ("x", 10), ("25", 25), (0, 1), (-3, 1), (99999, 200), (7.9, 7)):
            self.assertEqual(agentrun.clean_limit(value), want, value)


class StartStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [mock.patch.object(agentrun, "ROOT", root), mock.patch.object(agentrun, "LOG", root / "apply_web.log"),
                        mock.patch.object(agentrun, "STOP_FILE", root / "apply.stop"), mock.patch.object(agentrun, "_proc", None),
                        mock.patch.object(agentrun, "_info", {}),
                        mock.patch.object(agentrun, "EMAIL_LOG", root / "emails_web.log"), mock.patch.object(agentrun, "_eproc", None),
                        mock.patch.object(agentrun, "_einfo", {})]
        for p in self.patches:
            p.start()
        self.calls = []

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def popen(self, code=None):
        def fake(cmd, **kw):
            self.calls.append((cmd, kw))
            kw["stdout"].write(b"hello from the agent\n")
            return FakeProc(code)
        return fake

    def test_start_runs_the_agent_as_that_user_and_stop_file_is_cleared(self):
        agentrun.STOP_FILE.write_text("old")
        st = agentrun.start(42, 15, True, popen=self.popen())
        cmd, kw = self.calls[0]
        self.assertEqual(cmd[1:], ["main.py", "apply", "--autopilot", "--limit", "15", "--saved-filters"])
        self.assertEqual(kw["env"]["JOBFINDER_USER"], "42")
        self.assertEqual(kw["cwd"], str(agentrun.ROOT))
        self.assertFalse(agentrun.STOP_FILE.exists())
        self.assertTrue(st["running"])
        self.assertEqual((st["limit"], st["autopilot"]), (15, True))

    def test_a_second_start_while_running_is_refused(self):
        agentrun.start(1, 5, popen=self.popen())
        with self.assertRaises(UserError) as cm:
            agentrun.start(1, 5, popen=self.popen())
        self.assertEqual(cm.exception.code, "busy")
        self.assertEqual(len(self.calls), 1)

    def test_a_finished_agent_can_be_started_again_and_reports_its_exit(self):
        agentrun.start(1, 5, popen=self.popen(code=0))
        st = agentrun.status()
        self.assertEqual((st["running"], st["exit_code"]), (False, 0))
        self.assertIn("hello from the agent", st["log"][-1])
        agentrun.start(1, 5, popen=self.popen())
        self.assertEqual(len(self.calls), 2)

    def test_stop_writes_the_stop_file(self):
        agentrun.stop()
        self.assertTrue(agentrun.STOP_FILE.exists())

    def test_email_check_runs_main_emails_as_that_user(self):
        st = agentrun.email_start(42, popen=self.popen())
        cmd, kw = self.calls[0]
        self.assertEqual(cmd[1:], ["main.py", "emails"])
        self.assertEqual(kw["env"]["JOBFINDER_USER"], "42")
        self.assertTrue(st["running"])
        with self.assertRaises(UserError):
            agentrun.email_start(42, popen=self.popen())
        self.assertEqual(agentrun.email_command(dry_run=True, days=30)[1:], ["main.py", "emails", "--dry-run", "--days", "30"])
        self.assertEqual(agentrun.email_command(days=99999)[-1], "365")

    def test_email_status_reports_the_end_of_a_finished_check(self):
        agentrun.email_start(1, popen=self.popen(code=1))
        st = agentrun.email_status()
        self.assertEqual((st["running"], st["exit_code"]), (False, 1))
        self.assertIn("hello from the agent", st["log"][-1])

    def test_recent_counts_todays_outcomes(self):
        import json
        path = Path(agentrun.ROOT) / "apply_state.json"
        path.write_text(json.dumps({"a": {"outcome": "applied", "at": "2026-12-17 09:00", "company": "A", "title": "T", "note": "n", "url": "https://x"},
                                    "b": {"outcome": "flagged", "at": "2026-12-17 10:00", "company": "B", "title": "T2", "note": "q", "url": "javascript:x"},
                                    "c": {"outcome": "applied", "at": "2026-12-10 10:00", "company": "C", "title": "T3"}}), encoding="utf-8")
        r = agentrun.recent(path, "2026-12-17")
        self.assertEqual(r["today"], {"applied": 1, "flagged": 1})
        self.assertEqual([i["company"] for i in r["items"]], ["B", "A", "C"])
        self.assertEqual(r["items"][0]["url"], "")                      # only web addresses are passed on
        self.assertEqual(agentrun.recent(Path(agentrun.ROOT) / "missing.json")["items"], [])

    def test_the_default_limit_comes_from_the_saved_filters(self):
        import agentfilters
        with mock.patch.object(agentfilters, "load", lambda uid: {"limit": 25}):
            agentrun.start(3, None, popen=self.popen())
        self.assertEqual(self.calls[0][0][-3:], ["--limit", "25", "--saved-filters"])

    def test_status_before_anything_started(self):
        st = agentrun.status()
        self.assertEqual((st["running"], st["exit_code"], st["log"]), (False, None, []))


if __name__ == "__main__":
    unittest.main()
