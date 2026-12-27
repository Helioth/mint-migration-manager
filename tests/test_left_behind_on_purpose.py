"""The Timeshift measure never outlives the window, and what is left behind on
purpose (Ollama models, Timeshift snapshots) does not read as missing data."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine  # noqa: E402


def reset_timeshift_state():
    engine.stop_background_measures()
    engine._TIMESHIFT_RECORDS.clear()
    engine._TIMESHIFT_STOPPED.clear()


class FakeDuMixin:
    """A du in front of the real one on PATH: it records its priority and how often it ran."""

    def make_fake_du(self, seconds):
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.calls = Path(self.tmp.name) / "calls"
        script = self.bin / "du"
        script.write_text(
            "#!/bin/sh\n"
            f"echo \"$$ $(ps -o ni= -p $$ | tr -d ' ')\" >> '{self.calls}'\n"
            f"sleep {seconds}\n"
            "printf '4096\\t%s\\n' \"$5\"\n", encoding="utf-8")
        script.chmod(0o755)
        self.env = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def snapshots(self, count=2):
        folder = Path(self.tmp.name) / "timeshift"
        for index in range(count):
            (folder / "snapshots" / f"2026-12-0{index + 1}_10-00-01").mkdir(parents=True, exist_ok=True)
        return str(folder)

    def du_runs(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def alive(self, pid):
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        stat = Path(f"/proc/{pid}/stat")
        return stat.exists() and stat.read_text().split(")")[-1].split()[0] != "Z"


class TimeshiftMeasureTests(FakeDuMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        reset_timeshift_state()
        self.addCleanup(reset_timeshift_state)

    def wait_for_runs(self, count, seconds=10):
        deadline = time.monotonic() + seconds
        while len(self.du_runs()) < count and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.du_runs()

    def test_the_measure_runs_at_the_lowest_priority(self):
        self.make_fake_du(0)
        found = engine.timeshift_snapshots((self.snapshots(),))
        self.assertEqual(found[0]["bytes"], 4096)
        self.assertEqual(self.du_runs()[0].split()[1], "19")

    def test_closing_the_window_stops_a_running_measure(self):
        self.make_fake_du(30)
        engine.timeshift_snapshots((self.snapshots(),), wait=False)
        runs = self.wait_for_runs(1)
        self.assertEqual(len(runs), 1)
        pid = runs[0].split()[0]
        self.assertTrue(self.alive(pid))
        started = time.monotonic()
        engine.stop_background_measures()
        deadline = time.monotonic() + 5
        while self.alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self.alive(pid), "du still runs after the window closed")
        self.assertLess(time.monotonic() - started, 6)

    def test_a_second_analysis_does_not_start_a_second_measure(self):
        self.make_fake_du(1)
        folder = self.snapshots()
        first = engine.timeshift_snapshots((folder,), wait=False)
        self.wait_for_runs(1)
        second = engine.timeshift_snapshots((folder,), wait=False)
        self.assertIs(first[0], second[0])
        deadline = time.monotonic() + 10
        while first[0].get("running") and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(first[0]["bytes"], 4096)
        engine.timeshift_snapshots((folder,), wait=False)
        time.sleep(0.3)
        self.assertEqual(len(self.du_runs()), 1, "the size known in this run is measured again")

    def test_a_new_snapshot_is_measured_again(self):
        self.make_fake_du(0)
        folder = self.snapshots(2)
        engine.timeshift_snapshots((folder,))
        self.snapshots(3)
        found = engine.timeshift_snapshots((folder,))
        self.assertEqual(found[0]["snapshots"], 3)
        self.assertEqual(len(self.du_runs()), 2)

    def test_the_window_stops_the_measures_when_it_closes_and_before_a_restart(self):
        source = (Path(engine.__file__).with_name("mint_migration_manager.py")).read_text(encoding="utf-8")
        self.assertIn('self.connect("destroy", lambda *_: engine.stop_background_measures())', source)
        restart = source[source.index("def restart_application"):]
        self.assertLess(restart.index("engine.stop_background_measures()"), restart.index("os.execv"))


class LeftBehindOnPurposeTests(unittest.TestCase):
    ITEMS = [
        {"path": "/timeshift", "bytes": 124_600_000_000, "on_purpose": True,
         "reason": "Timeshift snapshots of the old system (3)"},
        {"path": "/usr/share/ollama/.ollama/models", "bytes": 66_800_000_000, "on_purpose": True,
         "reason": "Ollama models: 32 models"},
        {"path": "/mnt/Disk", "bytes": 48_000_000_000, "reason": "other disk, not read"},
        {"path": "/home/u/.cache/x", "bytes": 2048, "reason": "cache made again automatically"},
    ]

    def test_the_headline_sets_apart_what_is_left_on_purpose(self):
        totals = engine.not_included_totals(self.ITEMS)
        self.assertEqual((totals["count"], totals["on_purpose_count"]), (2, 2))
        headline = engine.not_included_headline(totals)
        self.assertTrue(headline.startswith("Not included: 2 items, " + engine.human_bytes(48_000_002_048)))
        self.assertIn("(+ " + engine.human_bytes(191_400_000_000) + " left on purpose)", headline)

    def test_the_headline_groups_thousands_without_eating_its_comma(self):
        headline = engine.not_included_headline({"count": 1234, "bytes": 10})
        self.assertEqual(headline, "Not included: 1,234 items, 10.0 B")
        self.assertEqual(engine.not_included_headline({"count": 1, "bytes": 0}), "Not included: 1 item, 0.0 B")

    def test_models_and_snapshots_are_marked_and_keep_their_mark(self):
        report = {"packages": {"ollama_folders": {"/srv/models": {"models": 3, "bytes": 9}}},
                  "timeshift": [{"path": "/timeshift", "snapshots": 2, "bytes": 7, "partial": False, "measured": True}]}
        items = engine.left_behind_on_purpose(report)
        self.assertEqual({item["path"] for item in items if item.get("on_purpose")}, {"/srv/models", "/timeshift"})
        cache = {"left_out": items + [{"path": "/x", "bytes": 5, "reason": "cache", "groups": [], "taken_by": []}]}
        with mock.patch.object(engine, "summarize_migration_inventory", return_value={"rows": {}}):
            found = engine.not_included(cache, {key: True for key in engine.MIGRATION_OPTION_ORDER})
        marked = {item["path"]: item.get("on_purpose", False) for item in found}
        self.assertEqual(marked, {"/srv/models": True, "/timeshift": True, "/x": False})

    def test_the_list_in_the_package_has_its_own_section_for_them(self):
        text = engine.not_included_markdown(self.ITEMS)
        main, _, rest = text.partition("## Left on purpose")
        self.assertIn("/mnt/Disk", main)
        self.assertNotIn("/timeshift", main)
        self.assertIn("/timeshift", rest)
        self.assertIn("/usr/share/ollama/.ollama/models", rest)
        self.assertIn("left on purpose)", main.splitlines()[4])


if __name__ == "__main__":
    unittest.main()
