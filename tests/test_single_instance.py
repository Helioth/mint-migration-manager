"""One window per account: the kernel holds the lock, and a second start shows the first window."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import single_instance

ROOT = Path(__file__).resolve().parents[1]
HOLD = "import single_instance, sys, time; print(single_instance.acquire(sys.argv[1]) is not None, flush=True); "
# The real start of the program; the analysis of this computer and the dialogs are replaced.
START = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
import mint_migration_manager as app
app.MainWindow.load_saved_analysis = lambda self: None
app.Gtk.MessageDialog.run = lambda dialog: print("DIALOG", dialog.get_property("text"), flush=True)
plain_log = app.MainWindow.log
def log(self, message):
    print("LOG", message, flush=True)
    plain_log(self, message)
app.MainWindow.log = log
app.engine.apt_available = lambda: True  # one dialog at most in these tests, on any distribution
app.main()
print("END", flush=True)
"""


class LockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mmm-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "state/instance.lock"

    def start(self, more):
        process = subprocess.Popen([sys.executable, "-B", "-c", HOLD + more, str(self.path)], cwd=ROOT,
                                   stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline(), "True\n")
        return process

    def take(self):
        descriptor = single_instance.acquire(self.path)
        if descriptor is not None:
            os.close(descriptor)
        return descriptor is not None

    def test_one_holder_at_a_time_and_a_killed_program_leaves_nothing(self):
        other = self.start("time.sleep(60)")
        self.assertFalse(self.take())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        other.send_signal(signal.SIGKILL)
        other.wait()
        self.assertTrue(self.take())

    def test_a_command_started_by_the_program_does_not_keep_the_lock(self):
        other = self.start("import subprocess; subprocess.Popen(['sleep', '3'], stdout=subprocess.DEVNULL)")
        other.wait()
        self.assertTrue(self.take())

    def test_the_restart_of_the_program_takes_the_lock_again(self):
        other = self.start("import os; os.execv(sys.executable, [sys.executable, '-B', '-c', "
                           + repr(HOLD + "time.sleep(60)") + ", sys.argv[1]])")
        self.assertEqual(other.stdout.readline(), "True\n")
        self.assertFalse(self.take())

    def test_a_place_that_refuses_is_an_error_not_another_window(self):
        self.path.parent.write_text("a file")
        with self.assertRaises(OSError):
            single_instance.acquire(self.path)
        self.path.parent.unlink()
        self.path.parent.mkdir()
        self.path.symlink_to(self.path.parent / "elsewhere")
        with self.assertRaises(OSError):
            single_instance.acquire(self.path)


@unittest.skipUnless(shutil.which("xvfb-run") and shutil.which("dbus-run-session"), "xvfb-run or D-Bus missing")
class SecondStartTests(unittest.TestCase):
    def run_twice(self, session):
        """Output of two starts of the program, the second while the first is open."""
        with tempfile.TemporaryDirectory(prefix="mmm-") as home:
            environment = {"HOME": home, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "NO_AT_BRIDGE": "1",
                           "GSETTINGS_BACKEND": "memory", "PYTHONDONTWRITEBYTECODE": "1",
                           **({} if session else {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"})}
            Path(home, "start.py").write_text(START)
            Path(home, "twice.sh").write_text(f"""
start() {{ {sys.executable} -B {home}/start.py {ROOT}; }}
start > {home}/first & first=$!
for _ in $(seq 100); do grep -q "Application started" {home}/first && break; sleep 0.1; done
sleep 0.5
start > {home}/second; echo "code $?" >> {home}/second
for _ in $(seq 30); do grep -q "brought to the front" {home}/first && break; sleep 0.1; done
kill -0 $first && echo "OPEN" >> {home}/first
kill $first; wait $first
""")
            command = ["xvfb-run", "-a", "bash", f"{home}/twice.sh"]
            subprocess.run((["dbus-run-session", "--"] if session else []) + command, env=environment, timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            return Path(home, "first").read_text(), Path(home, "second").read_text()

    def test_the_first_window_is_shown_instead_of_a_second_one(self):
        first, second = self.run_twice(session=True)
        self.assertIn("its window is brought to the front", first)
        self.assertIn("OPEN", first)
        self.assertEqual(second, "END\ncode 0\n")

    def test_without_a_session_bus_the_second_start_explains_itself(self):
        first, second = self.run_twice(session=False)
        self.assertIn("OPEN", first)
        self.assertEqual(second, "DIALOG Mint Migration Manager is already open\nEND\ncode 0\n")


if __name__ == "__main__":
    unittest.main()
