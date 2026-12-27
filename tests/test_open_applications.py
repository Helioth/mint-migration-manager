"""Browsers and mail clients open while their profile is copied, told from their profile lock."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cleanup_targets  # noqa: E402
import engine  # noqa: E402
import open_applications  # noqa: E402

HOST = socket.gethostname()


def process(names, places=(), uid=None, pid=4242, started=None):
    return cleanup_targets.Process(pid, os.getuid() if uid is None else uid, frozenset(names), tuple(places),
                                   started)


class OpenApplicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        for folder in (".config/google-chrome/Default", ".config/chromium/Default", ".thunderbird/x.default",
                       ".mozilla/firefox/y.default", "snap/chromium/common/chromium/Default"):
            (self.home / folder).mkdir(parents=True)
        self.inventory = {"entries": [
            (str(self.home / ".config/google-chrome/Default/Cookies"), 1, 10, ["personal_data"]),
            (str(self.home / ".config/chromium/Default/Cookies"), 2, 10, ["personal_data"]),
            (str(self.home / "snap/chromium/common/chromium/Default/Cookies"), 2, 10, ["personal_data"]),
            (str(self.home / ".thunderbird/x.default/abook.sqlite"), 3, 10, ["other_home"]),
        ]}
        self.every = {key: True for key in engine.MIGRATION_OPTION_ORDER}

    def lock(self, relative, target):
        path = self.home / relative
        if os.path.lexists(path):
            path.unlink()
        path.symlink_to(target)

    def running(self, processes, options=None, inventory=None):
        return open_applications.running(self.home, self.inventory if inventory is None else inventory,
                                         self.every if options is None else options, processes)

    def test_open_browsers_and_mail_on_selected_profiles_are_named(self):
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-4242")
        self.lock(".thunderbird/x.default/lock", "127.0.1.1:+4243")
        found = self.running([process({"chrome"}, ["/opt/google/chrome/chrome"]),
                              process({"thunderbird"}, pid=4243), process({"bash"}, pid=4244)])
        self.assertEqual(found, ["Google Chrome", "Thunderbird"])
        # a copy of python3 called chrome, holding the lock as Chrome does
        self.assertEqual(self.running([process({"chrome", "python3.12"}, ["/usr/bin/python3.12"])]),
                         ["Google Chrome"])

    def test_chromium_named_chrome_is_named_by_the_profile_it_locks(self):
        self.lock("snap/chromium/common/chromium/SingletonLock", f"{HOST}-4242")
        found = self.running([process({"chrome"}, ["/snap/chromium/3000/usr/lib/chromium-browser/chrome"])])
        self.assertEqual(found, ["Chromium"])

    def test_profile_left_out_absent_or_another_account_is_not_asked(self):
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-4242")
        chrome = process({"chrome"}, ["/opt/google/chrome/chrome"])
        self.assertEqual(self.running([chrome], {**self.every, "personal_data": False}), [])
        self.lock(".mozilla/firefox/y.default/lock", "127.0.1.1:+4242")
        self.assertEqual(self.running([process({"firefox"})]), [])  # profile present but not in the inventory
        self.assertEqual(self.running([process({"evolution"})]), [])  # no profile at all
        self.assertEqual(self.running([process({"chrome"}, uid=os.getuid() + 1)]), [])

    def test_a_chrome_program_without_the_profile_lock_is_not_the_browser(self):
        """Puppeteer, Playwright or an application shipping a "chrome" program, in its own profile."""
        for places in (["/opt/google/chrome/chrome"], [str(self.home / ".cache/puppeteer/chrome/linux/chrome")],
                       [str(self.home / ".cache/ms-playwright/chromium-1140/chrome-linux/chrome")],
                       ["/opt/SomeApp/chrome"]):
            with self.subTest(places=places):
                self.assertEqual(self.running([process({"chrome"}, places)]), [])
                self.assertEqual(self.running([process({"chrome"}, places)], inventory={}), [])
        self.assertEqual(self.running([process({"firefox"}), process({"thunderbird"})]), [])

    def test_a_lock_left_behind_does_not_count(self):
        chrome = process({"chrome"}, ["/opt/google/chrome/chrome"])
        self.lock(".config/google-chrome/SingletonLock", f"another-computer-{chrome.pid}")
        self.assertEqual(self.running([chrome]), [])                      # profile copied from elsewhere
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-{chrome.pid}")
        self.assertEqual(self.running([process({"bash"})]), [])          # crash: the pid now belongs to bash
        self.assertEqual(self.running([]), [])                            # crash: nobody has this pid
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-no-pid")
        self.assertEqual(self.running([chrome]), [])
        self.lock(".thunderbird/x.default/lock", f"127.0.1.1:+{chrome.pid}")
        self.assertEqual(self.running([chrome]), [])                      # a Mozilla lock held by Chrome?

    def test_a_pid_given_again_after_a_crash_does_not_count(self):
        """The lock was made before the process holding its pid started: another program, same name."""
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-4242")
        made = time.time() - 3600
        os.utime(self.home / ".config/google-chrome/SingletonLock", (made, made), follow_symlinks=False)
        places = ["/opt/google/chrome/chrome"]
        self.assertEqual(self.running([process({"chrome"}, places, started=time.time())]), [])
        self.assertEqual(self.running([process({"chrome"}, places, started=made - 5)]), ["Google Chrome"])
        self.assertEqual(self.running([process({"chrome"}, places, started=made + 30)]), ["Google Chrome"])
        self.assertEqual(self.running([process({"chrome"}, places)]), ["Google Chrome"])  # start unknown: in use

    def test_a_pid_given_again_to_a_browser_of_another_profile_does_not_count(self):
        """The pid of a crashed Chrome now belongs to a Puppeteer chrome working in its own profile."""
        work = self.home / "programs/cache/puppeteer/chrome-linux64/chrome"
        work.parent.mkdir(parents=True)
        shutil.copy(sys.executable, work)
        child = subprocess.Popen([str(work), "-c", "import time; time.sleep(30)", "--user-data-dir=/tmp/pptr-x",
                                  "--headless"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-{child.pid}")  # made after its start
        time.sleep(0.2)
        self.assertEqual(open_applications.running(self.home, None, self.every), [])
        self.assertFalse(cleanup_targets.Context(self.home).profile_in_use(self.home / ".config/google-chrome"))
        # the same program naming this very profile holds it
        same = subprocess.Popen([str(work), "-c", "import time; time.sleep(30)",
                                 f"--user-data-dir={self.home}/.config/google-chrome/"])
        self.addCleanup(same.wait)
        self.addCleanup(same.kill)
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-{same.pid}")
        time.sleep(0.2)
        self.assertTrue(cleanup_targets.Context(self.home).profile_in_use(self.home / ".config/google-chrome"))

    def program(self, path, *arguments, holding=None, cwd=None):
        """A copy of python at a browser's path; holding: a file it keeps open, as a browser keeps its databases."""
        path = self.home / "programs" / path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            shutil.copy(sys.executable, path)
        code = "import time; time.sleep(30)"
        if holding:
            holding.parent.mkdir(parents=True, exist_ok=True)
            code = "import sys, time; f = open(sys.argv[1], 'a'); open(sys.argv[1] + '.ready', 'w').close(); " \
                   "time.sleep(30)"
            arguments = (str(holding), *arguments)
        child = subprocess.Popen([str(path), "-c", code, *arguments], cwd=cwd)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        deadline = time.monotonic() + 10
        while holding and not Path(str(holding) + ".ready").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)
        return child

    def test_an_open_chrome_stays_open_after_the_clock_was_set_forward(self):
        """The lock looks an hour older than the browser; the files it holds in the profile decide."""
        profile = self.home / ".config/google-chrome"
        chrome = self.program("opt/google/chrome/chrome", holding=profile / "Default/History")
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-{chrome.pid}")
        made = time.time() - 3600
        os.utime(profile / "SingletonLock", (made, made), follow_symlinks=False)
        self.assertEqual(open_applications.running(self.home, None, self.every), ["Google Chrome"])
        self.assertTrue(cleanup_targets.Context(self.home).profile_in_use(profile))

    def test_a_browser_holding_no_file_of_the_profile_holds_it_only_while_starting(self):
        """A clock set back, or a pid given again, cannot keep a closed profile "open" for long."""
        profile = self.home / ".config/google-chrome"
        chrome = self.program("opt/google/chrome/chrome")
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-{chrome.pid}")  # dates agree
        self.assertEqual(open_applications.running(self.home, None, self.every), ["Google Chrome"])  # starting
        with mock.patch.object(cleanup_targets, "process_age", return_value=3600):
            self.assertEqual(open_applications.running(self.home, None, self.every), [])
            self.assertFalse(cleanup_targets.Context(self.home).profile_in_use(profile))
            # open files that cannot be read (another sandbox): the dates decide, as before
            with mock.patch.object(open_applications, "_files_inside", return_value=None):
                self.assertEqual(open_applications.running(self.home, None, self.every), ["Google Chrome"])
                made = time.time() - 3600
                os.utime(profile / "SingletonLock", (made, made), follow_symlinks=False)
                self.assertEqual(open_applications.running(self.home, None, self.every), [])

    def test_a_profile_named_through_a_link_is_named_once(self):
        """--user-data-dir=~/chromelink, a link to the default folder, is Google Chrome, once."""
        (self.home / "chromelink").symlink_to(self.home / ".config/google-chrome")
        chrome = self.program("opt/google/chrome/chrome", f"--user-data-dir={self.home}/chromelink")
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-{chrome.pid}")
        self.assertEqual(open_applications.running(self.home, None, self.every), ["Google Chrome"])
        self.assertEqual(len(open_applications.open_profiles(self.home)), 1)
        self.assertTrue(cleanup_targets.Context(self.home).profile_in_use(self.home / "chromelink"))

    def test_age_of_a_real_process_ignores_the_clock(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        with mock.patch.object(time, "time", return_value=time.time() + 86400):  # the clock, not the uptime
            age = cleanup_targets.process_age(child.pid)
        self.assertGreaterEqual(age, 0)
        self.assertLess(age, 10)
        self.assertIsNone(cleanup_targets.process_age(2 ** 22 + 7))

    def test_start_time_of_a_real_process_is_read(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        found = [item for item in cleanup_targets.running_processes() if item.pid == child.pid]
        self.assertEqual(len(found), 1)
        self.assertAlmostEqual(found[0].started, time.time(), delta=5)

    def test_a_literal_tilde_is_a_folder_name_as_chrome_reads_it(self):
        """Chrome does not expand a "~" the shell left; the profile is ./~/work."""
        work = self.home / "programs/opt/google/chrome-work/chrome"
        work.parent.mkdir(parents=True)
        shutil.copy(sys.executable, work)
        folder = self.home / "Documents"
        folder.mkdir()
        child = subprocess.Popen([str(work), "-c", "import time; time.sleep(30)", "--user-data-dir=~/work"],
                                 cwd=folder)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        time.sleep(0.2)
        found = dict((path, label) for label, path in open_applications.open_profiles(self.home))
        self.assertEqual(found.get(str(folder / "~/work")), "Google Chrome (profile ~/Documents/~/work)")
        self.assertNotIn(os.path.expanduser("~/work"), found)

    def test_real_processes_with_their_locks(self):
        """Real processes: a lock link, a lock the system holds (/proc/locks), profiles named on the command line."""
        work = self.home / "programs"
        started = []

        def start(path, *arguments, code="import time; time.sleep(30)"):
            path = work / path
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(sys.executable, path)
            child = subprocess.Popen([str(path), "-c", code, *arguments])
            started.append(child)
            return child

        def stop():
            for child in started:
                child.kill()
                child.wait()
            started.clear()

        self.addCleanup(stop)
        chrome = start("opt/google/chrome/chrome")
        self.lock(".config/google-chrome/SingletonLock", f"{HOST}-{chrome.pid}")
        headless = start("cache/puppeteer/chrome-linux64/chrome", "--user-data-dir=/tmp/puppeteer_dev_profile-x",
                         "--headless")
        lock = self.home / ".mozilla/firefox/y.default/.parentlock"
        holder = ("import fcntl, sys, time; f = open(sys.argv[1], 'a'); fcntl.lockf(f, fcntl.LOCK_EX); "
                  "open(sys.argv[1] + '.ready', 'w').close(); time.sleep(30)")
        start("usr/lib/firefox/firefox", str(lock), code=holder)
        work_profile = self.home / "Documents/chrome-work"
        start("opt/google/chrome-work/chrome", f"--user-data-dir={work_profile}")
        deadline = time.monotonic() + 10
        while not Path(str(lock) + ".ready").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)
        found = open_applications.running(self.home, None, self.every)
        self.assertEqual(sorted(found),
                         ["Firefox", "Google Chrome", "Google Chrome (profile ~/Documents/chrome-work)"])
        self.assertNotIn(("Google Chrome", "/tmp/puppeteer_dev_profile-x"),
                         open_applications.open_profiles(self.home))
        self.assertTrue(cleanup_targets.Context(self.home).profile_in_use(self.home / ".config/google-chrome"))
        self.assertIsNone(headless.poll())
        stop()
        self.assertEqual(open_applications.running(self.home, None, self.every), [])
        self.assertFalse(cleanup_targets.Context(self.home).profile_in_use(self.home / ".config/google-chrome"))

    def test_files_changed_during_the_copy_are_named_by_application(self):
        home = str(self.home)
        warnings = [
            {"path": f"{home}/.config/google-chrome/Default/Cookies", "kind": "changed", "error": "changed"},
            {"path": f"{home}/.config/google-chrome/Default/Cookies-journal", "kind": "changed", "error": "changed"},
            {"path": f"{home}/.thunderbird/x.default/global-messages-db.sqlite", "kind": "incomplete", "error": "x"},
            {"path": f"{home}/Documents/note.txt", "kind": "changed", "error": "changed"},
            {"path": f"{home}/.config/google-chrome/Default/Old", "kind": "absent", "error": "vanished"},
        ]
        changes = open_applications.changed_profile_files(warnings, self.home)
        self.assertEqual(changes, [
            {"application": "Google Chrome", "files": ["Default/Cookies", "Default/Cookies-journal"], "count": 2},
            {"application": "Thunderbird", "files": ["x.default/global-messages-db.sqlite"], "count": 1}])
        self.assertEqual(warnings[0]["application"], "Google Chrome")
        self.assertNotIn("application", warnings[3])
        self.assertEqual(open_applications.describe(changes)[0],
                         "• Google Chrome: Default/Cookies, Default/Cookies-journal")
        text = engine.not_included_markdown([], (), changes)
        self.assertIn("## To be done again: browser or mail databases changed during the copy", text)
        self.assertIn("- Google Chrome: Default/Cookies, Default/Cookies-journal", text)
        self.assertNotIn("To be done again", engine.not_included_markdown([], (), []))

    def test_long_lists_are_shortened(self):
        home = str(self.home)
        warnings = [{"path": f"{home}/.config/google-chrome/Default/IndexedDB/{index}.log", "kind": "changed"}
                    for index in range(20)]
        changes = open_applications.changed_profile_files(warnings, self.home)
        self.assertEqual(changes[0]["count"], 20)
        self.assertTrue(open_applications.describe(changes)[0].endswith("and 8 more"))


if __name__ == "__main__":
    unittest.main()
