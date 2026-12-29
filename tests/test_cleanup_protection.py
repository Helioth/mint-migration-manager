"""Chrome's secrets and the safety of each MMM target, on synthetic profiles."""
import ast
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import bleachbit_preset
import cleanup_targets
import migration_manager_cleanup_engine as engine

REAL_PROCESSES = cleanup_targets.running_processes
PROFILE = ".config/google-chrome/Default"
SAVED_ENTRIES = (
    "Cookies", "Login Data", "Login Data For Account", "Sessions/Session_1", "Session Storage/000003.log",
    "Local Storage/leveldb/000003.log", "IndexedDB/https_a_0.indexeddb.leveldb/1.log", "WebStorage/1/x",
    "Sync Data/LevelDB/000003.log", "Service Worker/Database/000003.log", "Service Worker/ScriptCache/a",
    "Preferences",
)
# What the user keeps ticked: allowed, no protected data involved.
ALLOWED = ["cache", "crash_reports", "form_history", "history", "search_engines", "vacuum"]
REFUSED = ["cookies", "passwords", "session", "site_data", "sync"]


def cleaner_xml(identity, label, options):
    """options: {name: action attributes as text}"""
    body = "".join(f'<option id="{name}"><label>{name}</label><action {action}/></option>'
                   for name, action in options.items())
    return f'<?xml version="1.0"?><cleaner id="{identity}"><label>{label}</label>{body}</cleaner>'


class Home(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        patch = mock.patch.object(cleanup_targets, "running_processes", return_value=[])
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, relative, size=5000):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    def preset(self, ticks, extra=""):
        path = self.home / ".config/bleachbit/bleachbit.ini"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = "".join(f"{tick} = {value}\n" for tick, value in ticks.items())
        path.write_text(f"[bleachbit]\nversion = 6\n{extra}\n[tree]\n{lines}", encoding="utf-8-sig")
        return path

    def verify(self, ticks=None, extra="", cleaners=None):
        if ticks is not None:
            self.preset(ticks, extra)
        found = bleachbit_preset.read_preset(self.home)
        return bleachbit_preset.verify(found, self.home, cleaners)

    def cleaners(self, **documents):
        folder = self.home / ".config/bleachbit/cleaners"
        folder.mkdir(parents=True, exist_ok=True)
        for name, text in documents.items():
            (folder / f"{name}.xml").write_text(text)
        return bleachbit_preset.load_cleaners(self.home, self.root / "none")

    def running(self, name, lock=None):
        """A process by this name; lock: the data folder whose SingletonLock it holds, as a browser does."""
        process = cleanup_targets.Process(1, os.getuid(), frozenset({name}), ())
        if lock:
            link = self.home / lock / "SingletonLock"
            if os.path.lexists(link):
                link.unlink()
            link.symlink_to(f"{socket.gethostname()}-1")
        return mock.patch.object(cleanup_targets, "running_processes", return_value=[process])

    def clean(self, identity, home=None):
        return engine.clean_custom_caches(home or self.home, selection=[identity])["details"][0]


class ChromePresetTests(Home):
    def test_each_box_that_erases_chrome_secrets_stops_the_line(self):
        for option in REFUSED:
            with self.subTest(option=option):
                allowed, reason = self.verify({"system.cache": "True", f"google_chrome.{option}": "True"})
                self.assertFalse(allowed)
                self.assertIn("untick: Google Chrome → " + bleachbit_preset.CHROME_PROTECTED_OPTIONS[option],
                              reason)

    def test_boxes_without_secrets_and_other_browsers_are_never_blocked(self):
        ticks = {f"google_chrome.{option}": "True" for option in ALLOWED}
        ticks |= {f"google_chrome.{option}": "False" for option in REFUSED}
        for browser in ("firefox", "chromium", "brave", "opera", "microsoft_edge", "vivaldi", "librewolf"):
            ticks |= {f"{browser}.{option}": "True" for option in ("cookies", "passwords", "session", "site_data")}
        self.assertEqual(self.verify(ticks), (True, ""))

    def test_unclear_value_of_a_protected_box_counts_as_ticked(self):
        self.assertFalse(self.verify({"system.cache": "True", "google_chrome.cookies": "maybe"})[0])

    def test_unreadable_or_unexpected_preset_is_not_verified(self):
        self.assertIn("no choice", self.verify()[1])  # no file
        path = self.preset({"system.cache": "True"})
        for content in (b"\x00\xff nothing", b"[bleachbit]\nversion = 1\n", b"[tree\nsystem.cache = True\n", b""):
            path.write_bytes(content)
            with self.subTest(content=content):
                allowed, reason = self.verify()
                self.assertFalse(allowed)
                self.assertIn("not checked", reason)
        path.unlink()
        path.mkdir()
        self.assertFalse(self.verify()[0])

    def test_personal_cleaner_that_reaches_chrome_is_found(self):
        for number, action in enumerate((
            'command="delete" search="walk.files" path="~/.config/google-chrome"',
            'command="delete" search="glob" path="~/.config/google-chrome/*/Login Data"',
            'command="delete" search="file" path="$XDG_CONFIG_HOME/google-chrome/Default/Cookies"',
            'command="delete" search="walk.all" path="~/.config"',
            'command="delete" search="deep" regex="^Cookies$"',
        )):
            cleaners = self.cleaners(mine=cleaner_xml("mine", "Mine", {"all": action}))
            with self.subTest(number=number):
                allowed, reason = self.verify({"mine.all": "True"}, cleaners=cleaners)
                self.assertFalse(allowed)
                self.assertIn("personal cleaner Mine → all", reason)
                self.assertTrue(self.verify({"mine.all": "False", "system.cache": "True"}, cleaners=cleaners)[0])

    def test_personal_cleaner_elsewhere_and_vacuum_are_accepted(self):
        cleaners = self.cleaners(mine=cleaner_xml("mine", "Mine", {
            "a": 'command="delete" search="walk.files" path="~/.cache/google-chrome"',
            "b": 'command="sqlite.vacuum" search="file" path="~/.config/google-chrome/Default/Cookies"',
            "c": 'command="delete" search="deep" regex="^Thumbs\\.db$"',
        }))
        self.assertEqual(self.verify({"mine.a": "True", "mine.b": "True", "mine.c": "True"}, cleaners=cleaners),
                         (True, ""))

    def test_custom_path_over_chrome_is_refused_only_when_its_box_is_ticked(self):
        link = self.home / "shortcut"
        (self.home / ".config/google-chrome").mkdir(parents=True)
        link.symlink_to(self.home / ".config/google-chrome")
        for path in (self.home / ".config", self.home / PROFILE, link):
            extra = f"[custom/paths]\n0_type = folder\n0_path = {path}\n"
            with self.subTest(path=path):
                allowed, reason = self.verify({"system.custom": "True"}, extra)
                self.assertFalse(allowed)
                self.assertIn("Custom", reason)
                self.assertTrue(self.verify({"system.custom": "False", "system.cache": "True"}, extra)[0])
        extra = f"[custom/paths]\n0_type = folder\n0_path = {self.home}/Old\n"
        self.assertTrue(self.verify({"system.custom": "True"}, extra)[0])

    def test_root_profile_custom_path_over_any_account_is_refused(self):
        self.preset({"system.custom": "True"}, "[custom/paths]\n0_type = folder\n0_path = /home/alice/.config\n")
        preset = bleachbit_preset.read_preset(self.home)
        self.assertFalse(bleachbit_preset.verify(preset, self.home, {}, homes=["/root", "/home/alice"])[0])
        self.assertTrue(bleachbit_preset.verify(preset, self.home, {}, homes=["/root", "/home/bob"])[0])

    def check_personal(self, path, homes=None, environ=None, search="file"):
        cleaners = self.cleaners(mine=cleaner_xml("mine", "Mine", {
            "all": f'command="delete" search="{search}" path="{path}"'}))
        self.preset({"mine.all": "True"})
        preset = bleachbit_preset.read_preset(self.home)
        return bleachbit_preset.verify(preset, self.home, cleaners, homes or [], environ or {})

    def test_root_personal_cleaner_with_a_path_into_another_account_is_refused(self):
        """The root profile reaches every account's Chrome."""
        alice = self.root / "alice"
        (alice / PROFILE).mkdir(parents=True)
        path = f"{alice}/{PROFILE}/Cookies"
        allowed, reason = self.check_personal(path, homes=["/root", str(alice)])
        self.assertFalse(allowed)
        self.assertIn("personal cleaner Mine → all", reason)
        self.assertTrue(self.check_personal(f"{alice}/Documents/old.txt", homes=["/root", str(alice)])[0])

    def test_any_variable_is_expanded_as_bleachbit_does(self):
        """$USER and other variables, and a variable that cannot be expanded."""
        user_path = f"{self.root}/$USER/{PROFILE}/Login Data"
        self.assertFalse(self.check_personal(user_path, environ={"USER": "home"})[0])
        self.assertFalse(self.check_personal("${MON_DOSSIER}/" + PROFILE + "/Cookies",
                                             environ={"MON_DOSSIER": str(self.home)})[0])
        allowed, reason = self.check_personal("$UNKNOWN/" + PROFILE + "/Cookies")
        self.assertFalse(allowed)
        self.assertIn("path impossible to check", reason)
        self.assertTrue(self.check_personal(f"{self.root}/$USER/.cache/old", environ={"USER": "home"})[0])
        self.assertTrue(self.check_personal("/var/tmp/$UNKNOWN/old")[0])
        self.assertFalse(self.check_personal("$UNKNOWN")[0])
        # Windows paths of the shipped LibreOffice cleaner stay plain text on Linux.
        self.assertTrue(self.check_personal("$APPDATA\\LibreOffice\\4\\user\\registrymodifications.xcu")[0])

    def test_path_through_a_link_to_chrome_is_refused(self):
        """The fixed part of the path is compared once its links are resolved."""
        (self.home / PROFILE).mkdir(parents=True)
        (self.home / "chromelink").symlink_to(self.home / ".config/google-chrome")
        for path in ("~/chromelink/Default/Login Data", "~/chromelink/*/Cookies", "~/chromelink/Default"):
            with self.subTest(path=path):
                self.assertFalse(self.check_personal(path)[0])
        (self.home / "other").mkdir()
        (self.home / "otherlink").symlink_to(self.home / "other")
        self.assertTrue(self.check_personal("~/autrelink/Default/Login Data")[0])

    def test_links_met_after_a_wildcard_or_before_dot_dot_are_followed(self):
        """BleachBit's glob and the system follow links wherever they are."""
        (self.home / PROFILE).mkdir(parents=True)
        (self.home / "chromelink").symlink_to(self.home / ".config/google-chrome")
        (self.home / "profile").symlink_to(self.home / PROFILE)
        (self.home / "links").mkdir()
        (self.home / "links/x").symlink_to(self.home / ".config/google-chrome")
        refused = [("~/*/Default/Cookies", "glob"), ("~/*/Default", "walk.all"), ("~/links/*", "walk.files"),
                   ("~/profile/../Default/Cookies", "file"), ("~/profile/../*/Login Data", "glob"),
                   ("~/links/*/../google-chrome/Default/Sessions", "glob")]
        for path, search in refused:
            with self.subTest(path=path, search=search):
                self.assertFalse(self.check_personal(path, search=search)[0])
        (self.home / "Documents/old").mkdir(parents=True)
        (self.home / "Documents/old/a.tmp").write_text("x")
        for path, search in (("~/*/old/*.tmp", "glob"), ("~/Documents/*", "walk.all"), ("~/links/*", "glob")):
            with self.subTest(path=path, search=search):
                self.assertTrue(self.check_personal(path, search=search)[0])
        self.preset({"system.custom": "True"}, "[custom/paths]\n0_type = folder\n0_path = ~/profile/../Default\n")
        self.assertFalse(bleachbit_preset.verify(bleachbit_preset.read_preset(self.home), self.home, {})[0])

    def test_bleachbit_rules_for_deep_scans_file_names_and_systems(self):
        """What BleachBit itself does with these cleaners."""
        (self.home / PROFILE).mkdir(parents=True)
        (self.home / "chromelink").symlink_to(self.home / ".config/google-chrome")
        (self.home / "stuff").mkdir()
        cookies = "~/.config/google-chrome/Default/Cookies"

        def check(action, name="mine", os_value=None):
            folder = self.home / ".config/bleachbit/cleaners"
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            system = f' os="{os_value}"' if os_value is not None else ""
            (folder / name).write_text(
                f'<?xml version="1.0"?><cleaner id="mine"><label>Mine</label><option id="all">'
                f'<label>tout</label><action{system} {action}/></option></cleaner>')
            self.preset({"mine.all": "True"})
            cleaners = bleachbit_preset.load_cleaners(self.home, self.root / "none")
            return bleachbit_preset.verify(bleachbit_preset.read_preset(self.home), self.home, cleaners)[0]

        refused = [
            ('command="delete" search="deep" path="~/chromelink" regex="^Cookies$"', "mine.xml", None),
            ('command="delete" search="deep" path="~/chromelink" wholeregex="Login Data$"', "mine.xml", None),
            ('command="delete" search="deep" path="~/chromelink" wholeregex="chromelink/Default/Cookies$"',
             "mine.xml", None),
            ('command="delete" search="deep" path="~/.config" nregex="\\.txt$"', "mine.xml", None),
            ('command="delete" search="deep" path="~/.config/google-chrome"', "mine.xml", None),
            ('command="delete" search="deep" path="~" nwholeregex="/Music/"', "mine.xml", None),
            (f'command="delete" search="file" path="{cookies}"', "mine.XML", None),
            (f'command="delete" search="file" path="{cookies}"', "mine.Xml", None),
            (f'command="delete" search="file" path="{cookies}"', "mine.xml", "!windows"),
            (f'command="delete" search="file" path="{cookies}"', "mine.xml", "linux,windows"),
            (f'command="delete" search="file" path="{cookies}"', "mine.xml", "unix,!macos"),
            (f'command="delete" search="file" path="{cookies}"', "mine.xml", "linux,unknown"),
        ]
        for action, name, os_value in refused:
            with self.subTest(action=action, name=name, os=os_value):
                self.assertFalse(check(action, name, os_value))
        allowed = [
            ('command="delete" search="deep" path="~/stuff" regex="\\.bak$"', "mine.xml", None),
            ('command="delete" search="deep" path="~" regex="\\.bak$"', "mine.xml", None),
            (f'command="delete" search="file" path="{cookies}"', "mine.xml", "windows"),
            (f'command="delete" search="file" path="{cookies}"', "mine.xml", "windows,macos"),
            (f'command="delete" search="file" path="{cookies}"', "mine.xml", "!linux"),
            (f'command="delete" search="file" path="{cookies}"', "mine.txt", None),
        ]
        for action, name, os_value in allowed:
            with self.subTest(action=action, name=name, os=os_value):
                self.assertTrue(check(action, name, os_value))

    def test_bleachbit_preview_is_read_with_links_and_line_breaks(self):
        """The files BleachBit itself lists."""
        profile = self.home / PROFILE
        (profile / "Local Storage/leveldb").mkdir(parents=True)
        for name in ("Cookies", "Login Data", "Local Storage/leveldb/000003.log", "History"):
            (profile / name).write_text("x")
        (profile / "Cache").mkdir()
        (self.home / "chromelink").symlink_to(self.home / ".config/google-chrome")
        (self.home / "stuff").mkdir()
        (self.home / "stuff/lien").symlink_to(profile / "Cookies")
        odd = self.home / "a\nDelete 1B "          # a folder name that looks like a second preview line
        odd.mkdir()
        (odd / "x").symlink_to(self.home / ".config/google-chrome")
        end = "\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\n"

        def objections(*lines):
            return bleachbit_preset.preview_objections("\n".join(lines) + end, self.home, [str(self.home)], {})

        home = str(self.home)
        refused = [
            f"Delete 1kB {home}/chromelink/Default/Cookies",
            f"Delete 1kB {home}/.config/google-chrome/Default/Local Storage/leveldb/000003.log",
            f"Delete 0B {home}/.config/google-chrome/Default",          # contains the secrets
            f"Delete 0B {home}/.config",
            f"Truncate 1kB {home}/.config/google-chrome/Default/Login Data",
            f"Clean cookies ?B {home}/.config/google-chrome/Default/Cookies",
            f"Clean file ?B {home}/stuff/lien",                         # rewritten: its link is followed
            f"Delete 1kB {home}/a\nDelete 1B /x/Default/Cookies",       # one name, two lines
        ]
        for line in refused:
            with self.subTest(line=line):
                self.assertTrue(objections(line))
        allowed = [
            f"Vacuum 1kB {home}/.config/google-chrome/Default/Login Data",
            f"Delete 1kB {home}/.config/google-chrome/Default/Cache/data_1",
            f"Clean file ?B {home}/.config/google-chrome/Default/History",
            f"Delete 1kB {home}/stuff/lien",                            # only the link goes
            f"Truncate 1kB {home}/stuff/lien",                          # O_NOFOLLOW
            "Clipboard ?B ",
        ]
        for line in allowed:
            with self.subTest(line=line):
                self.assertEqual(objections(line), [])
        self.assertIsNone(bleachbit_preset.preview_objections(f"Delete 1kB {home}/x\n", self.home, [home], {}))
        allowed, reason = bleachbit_preset.preview_verdict(refused[0] + end, self.home, [home], {})
        self.assertFalse(allowed)
        self.assertIn("BleachBit would erase “~/chromelink/Default/Cookies”", reason)

    def test_relative_paths_are_taken_from_the_folder_bleachbit_starts_in(self):
        """The user line starts in the home, the root line in "/", whatever MMM's own folder."""
        profile = self.home / PROFILE
        profile.mkdir(parents=True)
        for name in ("Cookies", "Login Data", "Preferences"):
            (profile / name).write_text("x")
        here = os.getcwd()
        os.chdir(self.root)  # MMM started from another folder than BleachBit's
        self.addCleanup(os.chdir, here)
        self.assertFalse(self.check_personal(f"{PROFILE}/Cookies")[0])
        self.assertFalse(self.check_personal(".", search="deep' regex='^Login Data$")[0])
        self.assertTrue(self.check_personal("Documents/old.txt")[0])
        # the root line: from "/", a relative path reaches every home
        relative = str(profile / "Cookies").lstrip("/")
        cleaners = self.cleaners(mine=cleaner_xml("mine", "Mine", {
            "all": f'command="delete" search="file" path="{relative}"'}))
        preset = bleachbit_preset.read_preset(self.home)
        allowed, reason = bleachbit_preset.verify(preset, self.root / "root", cleaners, [str(self.home)], {},
                                                  cwd="/")
        self.assertFalse(allowed)
        self.assertIn("personal cleaner Mine → all", reason)
        # and BleachBit's own preview, which prints the path as written
        end = "\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\n"
        self.assertFalse(bleachbit_preset.preview_verdict(f"Delete 4.1kB {relative}" + end, self.root / "root",
                                                          [str(self.home)], {}, cwd="/")[0])
        for line in (f"Delete 4.1kB {PROFILE}/Cookies", f"Delete 4.1kB ./{PROFILE}/Login Data"):
            with self.subTest(line=line):
                self.assertFalse(bleachbit_preset.preview_verdict(line + end, self.home, [str(self.home)], {})[0])
        self.assertTrue(bleachbit_preset.preview_verdict("Delete 1kB Documents/old.txt" + end, self.home,
                                                         [str(self.home)], {})[0])

    def test_every_preview_line_is_understood_or_counted_as_a_doubt(self):
        """A line MMM cannot read, or an external command, stops the line; known lines do not."""
        (self.home / PROFILE).mkdir(parents=True)
        (self.home / PROFILE / "Cookies").write_text("x")
        end = "\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\nSpecial operations: 2\nErrors: 1\n"

        def verdict(*lines):
            return bleachbit_preset.preview_verdict("\n".join(lines) + end, self.home, [str(self.home)], {})

        for line in ("Run external command: rm -f ~/.config/google-chrome/Default/Cookies ?B ",
                     "Espace disque potentiellement récupérable : 4,1kB", "Clipboard ?B",
                     "something BleachBit 7 might print", "Delete A lot. /tmp/x"):
            with self.subTest(line=line):
                allowed, reason = verdict(line)
                self.assertFalse(allowed)
                self.assertIn("BleachBit settings not checked, nothing was started: in the preview of BleachBit, ",
                              reason)
                # The message names the line itself, quoted, and what to do
                self.assertIn(f"“{line.rsplit(' ?B ', 1)[0].removeprefix('Run external command: ')}”", reason)
                self.assertIn("untick", reason)
        known = ["Delete 4KiB /tmp/x", "Delete 1.5MiB /tmp/y", "apt-get clean ?B ", "Clipboard ?B ",
                 "Supprimer 4,1kB /tmp/z",  # a file line all the same: its path is checked
                 f"Skip 0B {self.home}/{PROFILE}/Cookies", f"Vacuum 1kB {self.home}/{PROFILE}/Cookies",
                 "", *sorted(bleachbit_preset.PREVIEW_NOTES)]
        self.assertEqual(verdict(*known), (True, ""))
        self.assertEqual(bleachbit_preset.preview_objections("\n".join(known) + end, self.home, [], {}), [])

    def preview_read(self, data, cwd=None):
        """What MMM reads when a BleachBit prints these bytes (the same reader as the real run)."""
        program = self.root / "printer"
        program.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write({data!r})\n")
        program.chmod(0o755)
        reader = engine._Reader(engine._start_command([str(program)], separate_errors=True,
                                                      cwd=str(cwd or self.home)), 60).wait()
        return reader.output

    def test_names_with_a_carriage_return_a_tab_or_bytes_not_utf8_are_normal_paths(self):
        """Read as bytes and split on line feeds only; these names are files, not unknown lines."""
        end = b"Disk space to be recovered: 12kB\nFiles to be deleted: 3\n"
        names = [b"/tmp/x/a\rb", b"/tmp/x/tab\there", b"/tmp/x/\xff\xfe.tmp", b"/tmp/x/fin\r"]
        output = self.preview_read(b"".join(b"Delete 4kB " + name + b"\n" for name in names) + end)
        entries, doubts = bleachbit_preset.preview_lines(output, str(self.home))
        self.assertEqual(doubts, [])
        self.assertEqual([path for _label, path in entries], [os.fsdecode(name) for name in names])
        self.assertEqual(bleachbit_preset.preview_verdict(output, self.home, [str(self.home)], {}), (True, ""))
        # the same name inside a protected Chrome folder is refused, and named safely
        (self.home / PROFILE / "Local Storage").mkdir(parents=True)
        secret = f"{self.home}/{PROFILE}/Local Storage/a\rb".encode()
        output = self.preview_read(b"Delete 4kB " + secret + b"\n" + end)
        allowed, reason = bleachbit_preset.preview_verdict(output, self.home, [str(self.home)], {})
        self.assertFalse(allowed)
        self.assertIn(f"“~/{PROFILE}/Local Storage/a\\rb”", reason)

    def test_a_name_bleachbit_printed_with_question_marks_is_followed(self):
        """BleachBit 6 prints a byte that is not UTF-8 as “?”; a link so named still leads to Chrome."""
        (self.home / PROFILE).mkdir(parents=True)
        (self.home / PROFILE / "Cookies").write_text("x")
        os.symlink(self.home / ".config/google-chrome", os.fsencode(self.home) + b"/\xfflien")
        end = "\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\n"
        verdict = bleachbit_preset.preview_verdict(f"Delete 1kB {self.home}/?lien/Default/Cookies" + end,
                                                   self.home, [str(self.home)], {})
        self.assertFalse(verdict[0])
        self.assertTrue(bleachbit_preset.preview_verdict(f"Delete 1kB {self.home}/?other/Default/Cookies" + end,
                                                         self.home, [str(self.home)], {})[0])

    def test_bleachbit_46_free_space_note_is_known(self):
        note = ("Wiping free disk space erases remnants of files that were deleted without shredding. "
                "It does not free up space.")
        output = f"{note}\nDisk space to be recovered: 0B\nFiles to be deleted: 0\n"
        self.assertEqual(bleachbit_preset.preview_lines(output, "/"), ([], []))

    def test_a_refused_line_names_what_the_user_can_act_on(self):
        """Never a fragment alone: the file it follows and its folder, or the command, or the option."""
        (self.home / "docs").mkdir()
        (self.home / "docs" / "rapport\nfinal.txt").write_text("x")
        end = "\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\n"
        # a real name holding a line feed is put back together: no doubt at all
        self.assertTrue(bleachbit_preset.preview_verdict(f"Delete 1kB {self.home}/docs/rapport\nfinal.txt" + end,
                                                         self.home, [str(self.home)], {})[0])
        # a line after a file, with no such name on disk: the file and its folder are named
        allowed, reason = bleachbit_preset.preview_verdict(f"Delete 1kB {self.home}/docs/old\nmore" + end,
                                                           self.home, [str(self.home)], {})
        self.assertFalse(allowed)
        self.assertIn("the line “more” follows the file “~/docs/old”", reason)
        self.assertIn("in the folder “~/docs”", reason)
        self.assertIn("Rename or delete this file", reason)
        allowed, reason = bleachbit_preset.preview_verdict("Run external command: sh clean.sh ?B " + end,
                                                           self.home, [str(self.home)], {})
        self.assertIn("starts the external command “sh clean.sh”", reason)
        allowed, reason = bleachbit_preset.preview_verdict("odd\tline\x1b[0m" + end, self.home,
                                                           [str(self.home)], {})
        self.assertIn("the line “odd\\tline\\x1b[0m” is unknown to MMM", reason)
        self.assertIn("untick in BleachBit the option that prints it", reason)
        two = bleachbit_preset.preview_verdict("a\nb" + end, self.home, [str(self.home)], {})[1]
        self.assertIn("(2 lines of this kind)", two)

    def catalogue(self, language, messages):
        """A BleachBit catalogue (.mo) for a made-up language, in a folder of its own."""
        keys = sorted(messages)
        ids = b"".join(key.encode() + b"\0" for key in keys)
        texts = b"".join(messages[key].encode() + b"\0" for key in keys)
        count, start = len(keys), 28
        table, offset = b"", start + 16 * len(keys)
        for key in keys:
            table += struct.pack("<II", len(key.encode()), offset)
            offset += len(key.encode()) + 1
        for key in keys:
            table += struct.pack("<II", len(messages[key].encode()), offset)
            offset += len(messages[key].encode()) + 1
        head = struct.pack("<7I", 0x950412DE, 0, count, start, start + 8 * count, 0, 0)
        folder = self.root / "locale" / language / "LC_MESSAGES"
        folder.mkdir(parents=True)
        (folder / "bleachbit.mo").write_bytes(head + table + ids + texts)
        patch = mock.patch.object(bleachbit_preset, "LOCALE_FOLDER", str(self.root / "locale"))
        patch.start()
        self.addCleanup(patch.stop)

    def test_labels_of_a_forced_language_are_read_back_to_bleachbits_action(self):
        """Decided from the action, not from the translated word; unknown or shared words fail closed."""
        self.catalogue("xx_YY", {"Vacuum": "Compacter", "Delete": "Supprimer", "Skip": "Passer",
                                 "Pass": "Passer", "Truncate": "Tronquer"})
        self.assertEqual(bleachbit_preset.action_names("xx_YY"),
                         {"Compacter": "Vacuum", "Supprimer": "Delete", "Tronquer": "Truncate"})
        (self.home / PROFILE).mkdir(parents=True)
        for name in ("Cookies", "Login Data"):
            (self.home / PROFILE / name).write_text("x")
        (self.home / "lien").symlink_to(self.home / PROFILE / "Cookies")
        end = "\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\n"

        def verdict(line, forced="xx_YY"):
            return bleachbit_preset.preview_verdict(line + end, self.home, [str(self.home)], {}, forced=forced)

        self.assertEqual(verdict(f"Compacter 1kB {self.home}/{PROFILE}/Login Data"), (True, ""))
        self.assertEqual(verdict(f"Supprimer 1kB {self.home}/link"), (True, ""))  # only the link goes, as Delete
        for line, forced in ((f"Compacter 1kB {self.home}/{PROFILE}/Login Data", ""),   # not this language
                             (f"Passer 0B {self.home}/{PROFILE}/Cookies", "xx_YY"),     # a shared word
                             (f"Vacuum 1kB {self.home}/{PROFILE}/Cookies", "xx_YY"),    # not printed so here
                             (f"Supprimer 1kB {self.home}/{PROFILE}/Cookies", "xx_YY")):
            with self.subTest(line=line, forced=forced):
                allowed, reason = verdict(line, forced)
                self.assertFalse(allowed)
                self.assertIn("BleachBit would erase", reason)
        self.assertIsNone(bleachbit_preset.action_names(""))
        self.assertIsNone(bleachbit_preset.action_names("zz_ZZ"))  # no catalogue: BleachBit prints English

    @unittest.skipUnless(os.path.isfile("/usr/share/locale/en_CA/LC_MESSAGES/bleachbit.mo"), "no en_CA catalogue")
    def test_canadian_english_compacting_of_chrome_is_not_called_erasing(self):
        (self.home / PROFILE).mkdir(parents=True)
        (self.home / PROFILE / "Cookies").write_text("x")
        output = (f"Compact database 1kB {self.home}/{PROFILE}/Cookies\nDisk space to be recovered: 1kB\n"
                  "Files to be deleted: 0\n")
        self.assertEqual(bleachbit_preset.preview_verdict(output, self.home, [str(self.home)], {}, forced="en_CA"),
                         (True, ""))

    def test_quoted_writes_control_characters_and_bytes_out(self):
        text = os.fsdecode(f"{self.home}/a\r\n\tb".encode() + b"\xff\x07")
        self.assertEqual(bleachbit_preset.quoted(text, self.home), "“~/a\\r\\n\\tb\\xff\\x07”")
        self.assertEqual(bleachbit_preset.quoted("/tmp/x"), "“/tmp/x”")

    @unittest.skipUnless(os.path.isfile("/usr/share/bleachbit/Worker.py"), "BleachBit absent")
    def test_known_preview_messages_are_bleachbits_own(self):
        texts = set()
        for name in ("Constant.py", "Worker.py"):
            for node in ast.walk(ast.parse(Path("/usr/share/bleachbit", name).read_text())):
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_" and node.args \
                        and isinstance(node.args[0], ast.Constant):
                    texts.add(node.args[0].value)
        self.assertLessEqual(bleachbit_preset.PREVIEW_NOTES_6, texts)

    def test_external_command_in_a_ticked_cleaner_cannot_be_verified(self):
        cleaners = self.cleaners(mine=cleaner_xml("mine", "Mine", {"all": 'command="process" cmd="sh x.sh"'}))
        allowed, reason = self.verify({"mine.all": "True"}, cleaners=cleaners)
        self.assertFalse(allowed)
        self.assertIn("personal cleaner Mine → all (external command, impossible to check)", reason)

    def test_a_language_forced_in_bleachbit_is_named(self):
        """A fixed language whose preview MMM cannot read is named, with where to change it. the
        decision comes from the preview itself, so an English variant whose preview MMM reads is accepted."""
        french = "Supprimer 4,1kB /tmp/x\nEspace disque à récupérer : 4,1kB\nFichiers à supprimer : 1\n"
        french_summary = "Delete 4kB /tmp/x\nEspace disque à récupérer : 4kB\nDisk space to be recovered: 4kB\n"
        english = "Delete 4kB /tmp/x\nDisk space to be recovered: 4kB\nFiles to be deleted: 1\n"
        for extra, output, refused in (
                ("auto_detect_lang = False\nforced_language = fr", french, True),
                ("auto_detect_lang = False\nforced_language = fr", french_summary, True),
                ("auto_detect_lang = false\nforced_language = de_DE.UTF-8", french, True),
                ("auto_detect_lang = False\nforced_language = en_GB", english, False),
                ("auto_detect_lang = False\nforced_language = en_US", english, False),
                ("auto_detect_lang = False\nforced_language = en_GB", french, True),  # unread: still closed
                ("auto_detect_lang = True\nforced_language = fr", french, True),
                ("", english, False)):
            with self.subTest(extra=extra, output=output[:12]):
                self.preset({"system.cache": "True"}, extra)
                preset = bleachbit_preset.read_preset(self.home)
                self.assertTrue(bleachbit_preset.verify(preset, self.home, {})[0])  # no longer refused here
                allowed, reason = bleachbit_preset.preview_verdict(
                    output, self.home, [str(self.home)], {}, language=bleachbit_preset.language_problem(preset))
                self.assertEqual(allowed, not refused)
                if refused and preset.language:
                    self.assertIn(f"BleachBit is set to a fixed language ({preset.language.split('.')[0]}", reason)
                    self.assertIn("Preferences menu, “Languages” tab, tick “Auto-detect language”", reason)
                elif refused:
                    self.assertNotIn("fixed language", reason)
        self.preset({"system.cache": "True"}, "auto_detect_lang = False\nforced_language = fr")
        reason = bleachbit_preset.language_problem(bleachbit_preset.read_preset(self.home), administrator=True)
        self.assertIn("In BleachBit started as administrator", reason)

    def test_every_version_of_chrome_is_protected(self):
        """BleachBit 6.0.7 also cleans the profiles of Chrome Canary."""
        end = "\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\n"
        for folder in (".config/google-chrome", ".config/google-chrome-beta", ".config/google-chrome-unstable",
                       ".config/google-chrome-canary", ".var/app/com.google.Chrome/config/google-chrome",
                       ".var/app/com.google.ChromeDev/config/google-chrome"):
            profile = self.write(f"{folder}/Default/Login Data").parent
            with self.subTest(folder=folder):
                self.assertFalse(self.check_personal(f"~/{folder}/Default/Login Data")[0])
                for name, allowed in (("Login Data", False), ("Cookies", False), ("Cache/data_1", True)):
                    verdict = bleachbit_preset.preview_verdict(
                        f"Delete 1kB {profile}/{name}{end}", self.home, [str(self.home)], {})
                    self.assertEqual(verdict[0], allowed, name)

    def test_configuration_moved_with_xdg_config_home_is_followed(self):
        moved = self.root / "conf"
        (moved / "google-chrome/Default").mkdir(parents=True)
        path = f"{moved}/google-chrome/Default/Cookies"
        self.assertFalse(self.check_personal(path, environ={"XDG_CONFIG_HOME": str(moved)})[0])
        self.assertFalse(self.check_personal("$XDG_CONFIG_HOME/google-chrome/Default/Cookies",
                                             environ={"XDG_CONFIG_HOME": str(moved)})[0])

    @unittest.skipUnless(shutil.which("bleachbit"), "BleachBit absent")
    def test_shipped_definitions_agree_with_the_fixed_list(self):
        """Each Chrome option of the installed BleachBit that touches protected data is refused."""
        cleaners = bleachbit_preset.load_cleaners(self.home)
        for option in cleaners["google_chrome"][0].options:
            allowed = self.verify({f"google_chrome.{option}": "True"}, cleaners=cleaners)[0]
            self.assertEqual(allowed, option not in REFUSED, option)

    def test_box_ticked_after_the_analysis_is_caught_at_the_real_run(self):
        program = self.root / "bleachbit"
        program.write_text('#!/bin/sh\n[ "$1" = --version ] && { echo "BleachBit version 6.0.6"; exit 0; }\n'
                           f'echo "$*" >> "{self.root}/calls"\n'
                           'echo "Disk space recovered: 1MB"; echo "Disk space to be recovered: 1MB"\n')
        program.chmod(0o755)
        path = f"{self.root}:/usr/bin:/bin"
        with mock.patch.dict(os.environ, {"PATH": path}), \
                mock.patch.object(engine.kernel_leftovers, "find", return_value={}):
            self.preset({"system.cache": "True"})
            self.write(".cache/mesa_shader_cache/a")
            analysis = engine.analyse(home=self.home)
            self.preset({"system.cache": "True", "google_chrome.passwords": "True"})
            result = engine.run_cleanup(home=self.home, analysis=analysis, selection=["bleachbit-user", "mesa"])
        rows = {row["id"]: row for row in result["rows"]}
        self.assertEqual(rows["bleachbit-user"]["status"], "skipped")
        self.assertIn("Google Chrome → Passwords", rows["bleachbit-user"]["detail"])
        self.assertEqual(rows["mesa"]["status"], "done")
        self.assertEqual((self.root / "calls").read_text(),
                         "--preview --preset --except google_chrome.cookies,google_chrome.passwords,"
                         "google_chrome.session,google_chrome.site_data,google_chrome.sync\n")


class ChromeTargetTests(Home):
    def test_only_cache_storage_of_the_chrome_profile_is_emptied(self):
        kept = [self.write(f"{PROFILE}/{entry}") for entry in SAVED_ENTRIES]
        gone = self.write(f"{PROFILE}/Service Worker/CacheStorage/ab/cd")
        row = self.clean("chrome-cachestorage")
        self.assertEqual(row["status"], "done")
        self.assertFalse(gone.exists())
        self.assertEqual([path for path in kept if not path.exists()], [])

    def test_no_default_target_touches_chrome_secrets(self):
        kept = [self.write(f"{PROFILE}/{entry}") for entry in SAVED_ENTRIES]
        engine.clean_custom_caches(self.home, selection=[target.identity for target in cleanup_targets.TARGETS])
        self.assertEqual([path for path in kept if not path.exists()], [])

    def test_last_barrier_refuses_every_protected_place(self):
        for entry in (*SAVED_ENTRIES, "", "Service Worker", "IndexedDB", "Sync Data"):
            path = self.home / PROFILE / entry
            with self.subTest(entry=entry), self.assertRaises(cleanup_targets.TargetRefused):
                cleanup_targets.sweep(self.home, path, True, True)
        for path in (".config", ".config/google-chrome"):
            with self.subTest(path=path), self.assertRaises(cleanup_targets.TargetRefused):
                cleanup_targets.sweep(self.home, self.home / path, True, True)

    def test_open_browser_blocks_its_own_target_only(self):
        self.write(f"{PROFILE}/Preferences")
        self.write(".config/chromium/Default/Preferences")
        chrome = self.write(f"{PROFILE}/Service Worker/CacheStorage/a")
        chromium = self.write(".config/chromium/Default/Service Worker/CacheStorage/a")
        with self.running("chromium", ".config/chromium"):
            self.assertEqual(self.clean("chromium-cachestorage")["status"], "skipped")
            self.assertEqual(self.clean("chrome-cachestorage")["status"], "done")
        self.assertTrue(chromium.exists())
        self.assertFalse(chrome.exists())
        chrome.write_bytes(b"x")
        with self.running("chrome", ".config/google-chrome"):
            row = self.clean("chrome-cachestorage")
        self.assertIn("is open", row["detail"])
        self.assertTrue(chrome.exists())

    def test_a_chrome_program_in_another_profile_does_not_block_the_cleanup(self):
        """A headless "chrome" (Puppeteer) or a lock left by a crash is not the open browser."""
        self.write(f"{PROFILE}/Preferences")
        chrome = self.write(f"{PROFILE}/Service Worker/CacheStorage/a")
        with self.running("chrome"):
            self.assertEqual(self.clean("chrome-cachestorage")["status"], "done")
        self.assertFalse(chrome.exists())
        chrome.write_bytes(b"x")
        with self.running("bash", ".config/google-chrome"):
            self.assertEqual(self.clean("chrome-cachestorage")["status"], "done")
        self.assertFalse(chrome.exists())

    def test_linked_cache_storage_is_left(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        self.write(f"{PROFILE}/Preferences")
        (self.home / PROFILE / "Service Worker").mkdir()
        (self.home / PROFILE / "Service Worker/CacheStorage").symlink_to(outside)
        self.clean("chrome-cachestorage")
        self.assertTrue((outside / "keep").exists())


class OtherTargetTests(Home):
    def test_npx_tool_in_use_is_kept_and_the_others_go(self):
        used, free = self.write(".npm/_npx/aaa/node_modules/x/index.js"), self.write(".npm/_npx/bbb/f")
        process = subprocess.Popen(["/usr/bin/sleep", "60"], cwd=used.parent)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        with mock.patch.object(cleanup_targets, "running_processes", REAL_PROCESSES):
            for _attempt in range(50):
                if os.path.realpath(f"/proc/{process.pid}/cwd") == str(used.parent):
                    break
                time.sleep(0.02)
            row = self.clean("npx")
        self.assertTrue(used.exists())
        self.assertFalse(free.parent.exists())
        self.assertIn("1 tool(s) in use", row["detail"])

    def test_npx_named_on_a_command_line_or_held_open_counts_as_used(self):
        folder = self.home / ".npm/_npx/aaa"
        self.write(".npm/_npx/aaa/f")
        for place in (f"node {folder}/f", f"{folder}/f"):
            process = cleanup_targets.Process(1, 1, frozenset(), (place,))
            self.assertTrue(cleanup_targets.in_use(folder, [process]))
        self.assertFalse(cleanup_targets.in_use(folder, [cleanup_targets.Process(1, 1, frozenset(), ("/usr/bin/x",))]))

    def test_npx_link_is_refused(self):
        outside = self.root / "outside"
        (outside / "tool").mkdir(parents=True)
        (self.home / ".npm").mkdir()
        (self.home / ".npm/_npx").symlink_to(outside)
        self.assertEqual(self.clean("npx")["status"], "failed")
        self.assertTrue((outside / "tool").exists())

    def test_only_extensions_marked_obsolete_and_unreferenced_go(self):
        base = self.home / ".vscode/extensions"
        for name in ("a.b-1.0.0", "a.b-2.0.0", "c.d-1.0.0", "e.f-1.0.0"):
            self.write(f".vscode/extensions/{name}/package.json")
        (base / ".obsolete").write_text(json.dumps(
            {"a.b-1.0.0": True, "c.d-1.0.0": True, "e.f-1.0.0": False, "../../precious": True}))
        (base / "extensions.json").write_text(json.dumps([{"relativeLocation": "c.d-1.0.0"},
                                                          {"relativeLocation": "a.b-2.0.0"}]))
        precious = self.write("precious/doc")
        with self.running("code"):
            self.assertEqual(self.clean("vscode-extensions")["status"], "skipped")
        self.assertTrue((base / "a.b-1.0.0").exists())
        self.assertEqual(self.clean("vscode-extensions")["status"], "done")
        self.assertEqual(sorted(path.name for path in base.iterdir() if path.is_dir()),
                         ["a.b-2.0.0", "c.d-1.0.0", "e.f-1.0.0"])
        self.assertTrue(precious.exists())

    def test_vscode_caches_go_only_when_it_is_closed_and_settings_stay(self):
        caches = [self.write(f".config/Code/{name}/x") for name in ("CachedData", "CachedExtensionVSIXs", "logs")]
        settings = self.write(".config/Code/User/settings.json")
        with self.running("code"):
            self.assertIn("VS Code is open", self.clean("vscode-caches")["detail"])
        self.assertTrue(all(path.exists() for path in caches))
        self.clean("vscode-caches")
        self.assertFalse(any(path.exists() for path in caches))
        self.assertTrue(settings.exists())

    def test_old_inventories_go_and_the_current_one_stays(self):
        folder = ".local/state/mint-migration-manager"
        current = self.write(f"{folder}/inventory.sqlite3")
        old = self.write(f"{folder}/inventory.sqlite3.invalid-20261201")
        self.clean("mmm-inventories")
        self.assertTrue(current.exists())
        self.assertFalse(old.exists())

    def test_flatpak_data_is_unticked_and_installed_applications_are_kept(self):
        kept, gone = self.write(".var/app/org.a.Kept/x"), self.write(".var/app/org.b.Gone/x")
        program = self.root / "flatpak"
        program.write_text("#!/bin/sh\necho org.a.Kept\n")
        program.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{self.root}:/usr/bin:/bin"}):
            self.assertNotIn("flatpak-data", engine.default_selection())
            self.assertEqual(self.clean("flatpak-data")["status"], "done")
            self.assertTrue(kept.exists())
            self.assertFalse(gone.exists())
            gone = self.write(".var/app/org.b.Gone/x")
            program.write_text("#!/bin/sh\nexit 1\n")  # unreadable list: delete nothing
            self.assertEqual(self.clean("flatpak-data")["status"], "skipped")
        self.assertTrue(gone.exists())

    def test_folder_swapped_for_a_link_cannot_lead_outside(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        self.write(".cache/mesa_shader_cache/a/b")
        real_open = os.open

        def swap(path, flags, *arguments, **options):
            if path == "a":
                shutil.rmtree(self.home / ".cache/mesa_shader_cache/a")
                (self.home / ".cache/mesa_shader_cache/a").symlink_to(outside)
            return real_open(path, flags, *arguments, **options)

        with mock.patch.object(cleanup_targets.os, "open", side_effect=swap):
            self.clean("mesa")
        self.assertTrue((outside / "keep").exists())


if __name__ == "__main__":
    unittest.main()
