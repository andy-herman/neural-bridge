"""The off-Mac heartbeat (scripts/heartbeat.py, 2026-12-12)."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts import heartbeat as hb  # noqa: E402

NOW = datetime(2026, 12, 12, 17, 30, tzinfo=timezone.utc)

DUMP = """
 #12:
                 UUID: 1
                 Name: nb-loid-telegram
           Identifier: 8.com.andyherman.neural-bridge.loid-telegram
          Disposition: [enabled, disallowed, notified] (0x9)
 #13:
                 UUID: 2
                 Name: nb-council-telegram
           Identifier: 8.com.andyherman.neural-bridge.council-telegram
          Disposition: [enabled, allowed, notified] (0xb)
 #14:
           Identifier: 8.com.example.unwatched
          Disposition: [enabled, disallowed, notified] (0x9)
"""


class TestFleetCheck(unittest.TestCase):
    def test_all_running_is_ok(self):
        self.assertEqual(hb.fleet_check(running=lambda label: True), [])

    def test_names_each_job_that_is_down(self):
        down = {"com.andyherman.neural-bridge.loid-telegram", "ai.hermes.gateway"}
        problems = hb.fleet_check(running=lambda label: label not in down)
        self.assertEqual(sorted(problems), sorted(f"not running: {l}" for l in down))

    def test_job_running_reads_launchctl(self):
        fake = mock.Mock(stdout="\tstate = running\n\tpid = 12\n")
        with mock.patch.object(hb.subprocess, "run", return_value=fake):
            self.assertTrue(hb.job_running("x", uid=501))
        fake = mock.Mock(stdout='Could not find service "x" in domain for user gui: 501\n')
        with mock.patch.object(hb.subprocess, "run", return_value=fake):
            self.assertFalse(hb.job_running("x", uid=501))


class TestLoginItems(unittest.TestCase):
    def test_disallowed_watched_jobs_are_found(self):
        self.assertEqual(hb.disallowed_in_background(DUMP), ["com.andyherman.neural-bridge.loid-telegram"])

    def test_sfltool_output_after_a_hang_is_used(self):
        timeout = hb.subprocess.TimeoutExpired(["sfltool"], 30, output=DUMP)
        with mock.patch.object(hb.subprocess, "run", side_effect=timeout):
            self.assertIn("loid-telegram", hb.dump_background_items())
        empty = hb.subprocess.TimeoutExpired(["sfltool"], 30, output="")
        with mock.patch.object(hb.subprocess, "run", side_effect=empty):
            self.assertIsNone(hb.dump_background_items())


class TestDailyCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.usage = Path(self.tmp.name) / "usage"
        self.usage.mkdir()
        self.briefings = Path(self.tmp.name) / "briefings"
        self.briefings.mkdir()
        (self.briefings / f"{datetime.now().strftime('%Y-%m-%d')}.md").write_text("b")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, *rows):
        (self.usage / "claude-2026-12.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def row(self, hours_ago, job, ok=True, error="", route="api"):
        ts = (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"ts": ts, "job": job, "ok": ok, "error": error, "route": route}

    def check(self, dump=""):
        return hb.daily_check(now=NOW, dump=dump, usage_dir=self.usage, briefings_dir=self.briefings)

    def test_a_good_day_is_ok(self):
        self.write(self.row(10, "luna_checkin"), self.row(2, "agent_turn"))
        self.assertEqual(self.check(), [])

    def test_spend_limit_errors_fail_the_day(self):
        self.write(self.row(10, "luna_checkin"),
                   self.row(3, "needs_andy", ok=False,
                            error="exit_1:API Error: 400 You have reached your specified API usage limits"))
        [problem] = self.check()
        self.assertIn("spend limit", problem)

    def test_no_checkin_or_briefing_fails_the_day(self):
        self.write(self.row(30, "luna_checkin"), self.row(5, "luna_checkin", ok=False, error="exit_1:x"))
        for f in self.briefings.iterdir():
            f.unlink()
        problems = self.check()
        self.assertTrue(any("check-in" in p for p in problems))
        self.assertTrue(any("briefing" in p for p in problems))

    def test_login_items_count_only_when_readable(self):
        self.write(self.row(10, "luna_checkin"))
        self.assertEqual(self.check(dump=None), [], "sfltool hanging is not an alert")
        self.assertEqual(self.check(dump=DUMP),
                         ["switched off in Login Items: com.andyherman.neural-bridge.loid-telegram"])


class TestPinging(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Path(self.tmp.name) / "hc.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_unconfigured_runs_ping_nothing(self):
        with mock.patch.object(hb, "ping") as ping:
            self.assertEqual(hb.run("fleet", config_path=self.config), 0)
        ping.assert_not_called()

    def test_config_keeps_only_ping_urls(self):
        self.config.write_text(json.dumps({"fleet": "https://hc-ping.com/abc", "daily": "http://evil.example/x",
                                           "other": "https://hc-ping.com/def"}))
        self.assertEqual(hb.load_config(self.config), {"fleet": "https://hc-ping.com/abc"})

    def test_success_and_failure_pings(self):
        sent = []

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(req, timeout):
            sent.append((req.full_url, req.data.decode()))
            return Resp()
        with mock.patch.object(hb.urllib.request, "urlopen", side_effect=urlopen):
            self.assertTrue(hb.ping("https://hc-ping.com/abc", []))
            self.assertTrue(hb.ping("https://hc-ping.com/abc", ["not running: x"]))
        self.assertEqual(sent, [("https://hc-ping.com/abc", "ok"), ("https://hc-ping.com/abc/fail", "not running: x")])

    def test_a_failed_ping_is_retried_then_reported(self):
        with mock.patch.object(hb.urllib.request, "urlopen", side_effect=OSError("offline")), \
                mock.patch.object(hb.time, "sleep"):
            self.assertFalse(hb.ping("https://hc-ping.com/abc", [], attempts=3))

    def test_configure_saves_privately_and_rejects_other_urls(self):
        with mock.patch("builtins.input", side_effect=["https://hc-ping.com/f", "https://hc-ping.com/d"]):
            self.assertEqual(hb.configure(self.config), 0)
        self.assertEqual(hb.load_config(self.config), {"fleet": "https://hc-ping.com/f", "daily": "https://hc-ping.com/d"})
        self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), 0o600)
        with mock.patch("builtins.input", side_effect=["http://example.com/x"]):
            self.assertEqual(hb.configure(self.config), 1)


if __name__ == "__main__":
    unittest.main()
