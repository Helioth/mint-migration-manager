import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import cleanup_targets
import kernel_leftovers
import migration_manager_cleanup_engine as engine
import privileged_cleanup

CHROME_EXCLUDED = ("google_chrome.cookies,google_chrome.passwords,google_chrome.session,"
                   "google_chrome.site_data,google_chrome.sync")
PREVIEW_CALL = "bleachbit --preview --preset --except " + CHROME_EXCLUDED
CLEAN_CALL = "bleachbit --clean --preset --except " + CHROME_EXCLUDED


def blocks(path):
    return path.stat().st_blocks * 512


def write_preset(home, ticks, extra=""):
    folder = Path(home) / ".config/bleachbit"
    folder.mkdir(parents=True, exist_ok=True)
    text = "[bleachbit]\nauto_hide = True\n" + extra + "\n[tree]\n" + "".join(f"{tick} = True\n" for tick in ticks)
    (folder / "bleachbit.ini").write_text(text, encoding="utf-8-sig")


class Sandbox(unittest.TestCase):
    """Synthetic home, and fake bleachbit, flatpak and pkexec that only log how they are called."""

    CLEAN = "Disk space recovered: 5MB\nFiles deleted: 3\n"
    PREVIEW = "Delete 4MB {home}/.cache/thing/a\nDisk space to be recovered: 4MB\nFiles to be deleted: 1\n"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home, self.bin = self.root / "home", self.root / "bin"
        self.home.mkdir()
        self.bin.mkdir()
        self.log = self.root / "calls.log"
        self.program("bleachbit", 'case "$1" in --preview) cat "%s/preview";; *) cat "%s/clean";; esac; exit %s'
                     % (self.root, self.root, "0"))
        self.program("flatpak", 'exit 0')
        self.admin({"bleachbit": {"returncode": 0, "output": "Disk space recovered: 2MB"},
                    "flatpak": {"returncode": 0, "output": "finished", "bytes": 1000},
                    "kernels": {"returncode": 0, "output": "1 package", "bytes": 3000}})
        (self.root / "version").write_text("BleachBit version 6.0.6\n")
        (self.root / "clean").write_text(self.CLEAN)
        (self.root / "preview").write_text(self.PREVIEW.format(home=self.home))
        write_preset(self.home, ["system.cache"])
        for patch in (
            mock.patch.dict(os.environ, {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home)}),
            mock.patch.object(engine, "FLATPAK_SYSTEM_REPO", self.bin),
            mock.patch.object(engine.kernel_leftovers, "find", side_effect=fake_kernel_find),
            mock.patch.object(cleanup_targets, "running_processes", return_value=[]),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    @property
    def PREVIEW_FIRST(self):
        """The control preview made right before --clean answers as BleachBit would."""
        return f'[ "$1" = --preview ] && {{ cat "{self.root}/preview"; exit 0; }}\n'

    def program(self, name, body):
        path = self.bin / name
        # MMM asks BleachBit its version first; the answer is the file “version”, not logged.
        version = f'[ "$1" = --version ] && {{ cat "{self.root}/version" 2>/dev/null; exit 0; }}\n' \
            if name == "bleachbit" else ""
        path.write_text(f'#!/bin/sh\n{version}echo "{name} $*" >> "{self.log}"\n{body}\n')
        path.chmod(0o755)

    def admin(self, answer=None, returncode=0):
        (self.root / "admin.json").write_text(json.dumps(answer) if answer is not None else "")
        self.program("pkexec", f'cat "{self.root}/admin.json"; exit {returncode}')

    def calls(self, name=""):
        text = self.log.read_text().splitlines() if self.log.exists() else []
        return [line for line in text if line.startswith(name)]

    def status(self, result):
        return {row["id"]: row["status"] for row in result["rows"]}


class BleachBitOutputTests(unittest.TestCase):
    def test_parse_recovered_bytes_decimal_and_binary_units(self):
        self.assertEqual(engine.parse_recovered_bytes("Disk space recovered: 103MB"),
                         103 * 1000 ** 2)
        self.assertEqual(engine.parse_recovered_bytes("Disk space recovered: 1.5GiB"),
                         int(1.5 * 1024 ** 3))
        self.assertEqual(engine.parse_recovered_bytes("Disk space recovered: 900kB"),
                         900 * 1000)

    def test_parse_missing_or_preview_total_as_unknown(self):
        self.assertIsNone(engine.parse_recovered_bytes("Files deleted: 12"))
        self.assertIsNone(engine.parse_recovered_bytes(
            "Disk space to be recovered: 12MB"))

    def test_preview_totals_and_open_applications_are_read(self):
        text = ("Delete 1MB /h/.cache/a/b\nDelete 2MB /h/.cache/a/c\nVacuum 0 B /h/.x/y\n"
                "Firefox cannot be cleaned because it is currently running.  Close it, and try again.\n"
                "Disk space to be recovered: 3MB\nFiles to be deleted: 2\n")
        self.assertEqual(engine.parse_preview(text), (3_000_000, 2))
        self.assertIsNone(engine.parse_preview("No operations selected"))
        self.assertEqual(engine.skipped_applications(text), ["Firefox"])
        self.assertIn("2.9 MB       2 files  ~/.cache/a", engine.preview_summary(text, "/h"))


class BleachBitPreferenceTests(unittest.TestCase):
    def test_preview_and_cleaning_use_the_same_saved_preset(self):
        self.assertEqual(engine._command("/usr/bin/bleachbit"),
                         ["/usr/bin/bleachbit", "--clean", "--preset", "--except", CHROME_EXCLUDED])
        self.assertEqual(engine._command("/usr/bin/bleachbit", preview=True),
                         ["/usr/bin/bleachbit", "--preview", "--preset", "--except", CHROME_EXCLUDED])

    def test_admin_command_names_only_tasks_and_kernel_packages(self):
        with mock.patch.object(engine.shutil, "which", return_value="/usr/bin/pkexec"):
            command = engine._admin_command(["bleachbit", "kernels"], ["linux-headers-6.1.0-1"])
        self.assertEqual(command[:4], ["/usr/bin/pkexec", "/usr/bin/python3", "-I", "-B"])
        self.assertTrue(command[4].endswith("privileged_cleanup.py"))
        self.assertEqual(command[5:], ["--tasks", "bleachbit,kernels", "--kernel-packages", "linux-headers-6.1.0-1"])


class AnalysisTests(Sandbox):
    def test_analysis_measures_everything_and_deletes_nothing(self):
        cache = self.home / ".cache/mesa_shader_cache/x"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"x" * 9000)
        before = sorted(str(path) for path in self.home.rglob("*"))
        result = engine.analyse(home=self.home)
        self.assertEqual(before, sorted(str(path) for path in self.home.rglob("*")))
        items = {item["id"]: item for item in result["items"]}
        self.assertEqual(items["bleachbit-user"]["bytes"], 4_000_000)
        self.assertEqual(items["mesa"]["bytes"], blocks(cache))
        self.assertIsNone(items["bleachbit-admin"]["bytes"])
        self.assertIn("after the authorisation", items["bleachbit-admin"]["detail"])
        self.assertEqual(items["kernels"]["packages"], ["linux-headers-6.1.0-1"])
        self.assertTrue(all(item["ticked"] for item in result["items"]))
        self.assertEqual(self.calls(), [PREVIEW_CALL])  # never pkexec nor --clean

    def test_space_already_counted_by_bleachbit_is_not_added_twice(self):
        cache = self.home / ".cache/mesa_shader_cache/x"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"x" * 40960)
        (self.root / "preview").write_text(
            f"Delete 40.96kB {cache}\nDisk space to be recovered: 41kB\nFiles to be deleted: 1\n")
        items = engine.analyse(home=self.home)["items"]
        self.assertEqual(engine.selection_total(items, ["bleachbit-user", "mesa"]), (41_000, False))
        self.assertEqual(engine.selection_total(items, ["mesa"]), (40960, False))
        self.assertTrue(engine.selection_total(items, ["bleachbit-admin"])[1])

    def test_open_applications_and_wanted_erasures_are_named_before_cleaning(self):
        write_preset(self.home, ["firefox.cookies", "firefox.passwords", "system.trash", "google_chrome.cache"])
        browsers = [cleanup_targets.Process(1, os.getuid(), frozenset({name}), ()) for name in ("firefox", "chrome")]
        with mock.patch.object(cleanup_targets, "running_processes", return_value=browsers):
            result = engine.analyse(home=self.home)
        if not Path("/usr/share/bleachbit/cleaners/firefox.xml").exists():
            self.skipTest("BleachBit absent")
        self.assertIn("Firefox", result["running"])
        self.assertIn("Google Chrome", result["running"])
        self.assertIn("trash emptied", result["choices"])
        self.assertTrue(any(text.startswith("Firefox: cookies, passwords") for text in result["choices"]))
        user = result["items"][0]
        self.assertEqual((user["blocked"], user["ticked"]), ("", True))  # Firefox: not blocked, on purpose

    def test_failed_preview_is_not_shown_as_a_size(self):
        self.program("bleachbit", "echo boum; exit 3")
        user = engine.analyse(home=self.home)["items"][0]
        self.assertIsNone(user["bytes"])
        self.assertIn("code 3", user["blocked"])
        self.assertFalse(user["ticked"])


class PreviewCheckTests(Sandbox):
    """BleachBit's own preview decides, at the analysis and again right before --clean."""

    def chrome_in_preview(self):
        profile = self.home / ".config/google-chrome/Default"
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text("db")
        (self.root / "preview").write_text(
            f"Delete 4MB {self.home}/.cache/thing/a\nDelete 1kB {profile}/Cookies\n"
            "Disk space to be recovered: 4MB\nFiles to be deleted: 2\n")

    def test_analysis_refuses_what_only_the_preview_shows(self):
        self.chrome_in_preview()
        item = engine.analyse(home=self.home)["items"][0]
        self.assertFalse(item["ticked"])
        self.assertIn("according to its own preview, BleachBit would erase “~/.config/google-chrome/Default/Cookies”",
                      item["blocked"])

    def test_preview_is_made_again_right_before_cleaning(self):
        analysis = engine.analyse(home=self.home)
        self.assertEqual(analysis["items"][0]["blocked"], "")
        self.chrome_in_preview()  # a cleaner or a link that appeared after the analysis
        result = engine.run_cleanup(home=self.home, selection=["bleachbit-user"], analysis=analysis)
        row = result["rows"][0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("protect Google Chrome", row["detail"])
        self.assertEqual(self.calls("bleachbit"), [PREVIEW_CALL] * 2)

    def test_incomplete_or_failed_preview_runs_nothing(self):
        for body in ('[ "$1" = --preview ] && { echo "Delete 1kB /tmp/x"; exit 0; }; cat "%s/clean"' % self.root,
                     '[ "$1" = --preview ] && exit 4; cat "%s/clean"' % self.root):
            self.program("bleachbit", body)
            with self.subTest(body=body):
                row = engine.run_cleanup(home=self.home, selection=["bleachbit-user"])["rows"][0]
                self.assertEqual(row["status"], "skipped")
                self.assertIn("nothing was started", row["detail"])
        self.assertNotIn(CLEAN_CALL, self.calls("bleachbit"))


class WorkingFolderAndLanguageTests(Sandbox):
    """The user's BleachBit always starts in the home; a language forced in BleachBit is named."""

    def test_user_bleachbit_starts_in_the_home_whatever_mmm_s_folder(self):
        self.program("bleachbit", 'echo "folder $(pwd)" >> "%s"\n' % self.log + self.PREVIEW_FIRST
                     + 'cat "%s/clean"' % self.root)
        here = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, here)
        analysis = engine.analyse(home=self.home)
        self.assertEqual(analysis["items"][0]["blocked"], "")
        engine.run_cleanup(home=self.home, selection=["bleachbit-user"], analysis=analysis)
        self.assertEqual(self.calls("folder"), [f"folder {self.home}"] * 3)  # preview, control preview, clean

    FRENCH = "Supprimer 4,1kB {home}/.cache/thing/a\nEspace disque à récupérer : 4,1kB\nFichiers à supprimer : 1\n"

    def test_forced_language_is_named_at_the_analysis(self):
        # Decided from what BleachBit prints, not from the language name.
        write_preset(self.home, ["system.cache"], "auto_detect_lang = False\nforced_language = fr\n")
        (self.root / "preview").write_text(self.FRENCH.format(home=self.home))
        item = engine.analyse(home=self.home)["items"][0]
        self.assertFalse(item["ticked"])
        self.assertIn("BleachBit is set to a fixed language (fr)", item["blocked"])
        self.assertIn("“Languages” tab", item["blocked"])
        row = engine.run_cleanup(home=self.home, selection=["bleachbit-user"])["rows"][0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("fixed language", row["detail"])
        self.assertEqual(self.calls("bleachbit"), [PREVIEW_CALL] * 2)  # never --clean

    def test_an_english_variant_whose_preview_mmm_reads_is_accepted(self):
        for language in ("en_GB", "en_AU", "en_CA"):
            with self.subTest(language=language):
                write_preset(self.home, ["system.cache"], f"auto_detect_lang = False\nforced_language = {language}\n")
                item = engine.analyse(home=self.home)["items"][0]
                self.assertEqual(item["blocked"], "")
                self.assertTrue(item["ticked"])

    @unittest.skipUnless(os.path.isfile("/usr/share/locale/en_CA/LC_MESSAGES/bleachbit.mo"), "no en_CA catalogue")
    def test_canadian_english_vacuum_of_chrome_is_read_as_vacuum(self):
        """en_CA prints “Compact database” for Vacuum; decided from the action, as in English."""
        write_preset(self.home, ["system.cache"], "auto_detect_lang = False\nforced_language = en_CA\n")
        cookies = self.home / ".config/google-chrome/Default/Cookies"
        cookies.parent.mkdir(parents=True)
        cookies.write_text("x")
        (self.root / "preview").write_text(f"Compact database 1kB {cookies}\nDisk space to be recovered: 1kB\n"
                                           "Files to be deleted: 0\n")
        item = engine.analyse(home=self.home)["items"][0]
        self.assertEqual(item["blocked"], "")
        (self.root / "preview").write_text(f"Delete 1kB {cookies}\nDisk space to be recovered: 1kB\n"
                                           "Files to be deleted: 1\n")
        self.assertIn("BleachBit would erase", engine.analyse(home=self.home)["items"][0]["blocked"])

    def test_preview_without_its_summary_is_called_incomplete_not_failed(self):
        self.program("bleachbit", 'echo "Supprimer 4,1kB /tmp/x"; echo "Espace disque potentiellement : 4,1kB"')
        item = engine.analyse(home=self.home)["items"][0]
        self.assertIn("The preview of BleachBit is incomplete (no final summary): nothing was started", item["blocked"])
        self.assertNotIn("code 0", item["blocked"])


class VersionTests(Sandbox):
    """The boxes and the preview are checked against BleachBit 6; an older one is refused, and why."""

    def test_older_bleachbit_is_refused_at_the_analysis_without_a_preview(self):
        (self.root / "version").write_text("BleachBit version 4.6.0\n")
        item = engine.analyse(home=self.home)["items"][0]
        self.assertFalse(item["ticked"])
        self.assertIn("BleachBit 4.6.0 is installed", item["blocked"])
        self.assertIn("nothing was started for this line", item["blocked"])
        self.assertIn("https://www.bleachbit.org", item["blocked"])
        self.assertEqual(self.calls("bleachbit"), [])

    def test_missing_bleachbit_is_not_sent_to_the_package_of_the_distribution(self):
        """That package (4.6.0 in Linux Mint 22, 5.0.2 in 27) would be refused once installed."""
        found = shutil.which
        with mock.patch.object(engine.shutil, "which",
                               side_effect=lambda name, *a, **k: None if name == "bleachbit" else found(name, *a, **k)):
            items = {item["id"]: item for item in engine.analyse(home=self.home)["items"]}
        blocked = items["bleachbit-user"]["blocked"]
        self.assertNotIn("bleachbit package", blocked)
        for text in ("not installed", "https://www.bleachbit.org/download/linux", ".deb package", "not the AppImage",
                     "Linux Mint 27", "Ubuntu 26.04"):
            self.assertIn(text, blocked)
        self.assertNotIn("bleachbit-admin", items)

    def test_bleachbit_replaced_by_an_older_one_after_the_analysis_is_not_run(self):
        analysis = engine.analyse(home=self.home)
        self.assertEqual(analysis["items"][0]["blocked"], "")
        (self.root / "version").write_text("BleachBit version 4.6.0\n")
        row = engine.run_cleanup(home=self.home, selection=["bleachbit-user"], analysis=analysis)["rows"][0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("BleachBit 4.6.0 is installed", row["detail"])
        self.assertEqual(self.calls("bleachbit"), [PREVIEW_CALL])  # the analysis only

    def test_version_text(self):
        problem = engine.bleachbit_preset.version_problem
        self.assertEqual(problem("BleachBit version 6.0.6\n"), "")
        self.assertEqual(problem("BleachBit version 7.1\n"), "")
        self.assertIn("BleachBit 5.0.2 is installed", problem("BleachBit version 5.0.2"))
        self.assertIn(engine.bleachbit_preset.INSTALL_ADVICE, problem("BleachBit version 5.0.2"))
        self.assertIn("for the administrator line", problem("BleachBit version 4.6.0", administrator=True))
        self.assertEqual(problem(""), "")  # unreadable: the preset and the preview are still checked


class RunTests(Sandbox):
    def test_only_the_selected_lines_are_cleaned_with_a_single_authorisation(self):
        kept = self.home / ".cache/mesa_shader_cache/x"
        gone = self.home / ".npm/_cacache/y"
        for path in (kept, gone):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"x" * 5000)
        analysis = engine.analyse(home=self.home)
        self.log.unlink()
        result = engine.run_cleanup(home=self.home, analysis=analysis,
                                    selection=["npm-cache", "flatpak-system", "kernels"])
        self.assertTrue(kept.exists())
        self.assertFalse(gone.exists())
        self.assertEqual(self.status(result), {"npm-cache": "done", "flatpak-system": "done",
                                               "kernels": "done"})
        self.assertEqual(len(self.calls("pkexec")), 1)
        self.assertIn("--tasks flatpak,kernels --kernel-packages linux-headers-6.1.0-1", self.calls("pkexec")[0])
        self.assertEqual(self.calls("bleachbit"), [])
        self.assertEqual(result["title"], "Cleanup finished")
        self.assertEqual(result["total_bytes"], 4000 + 8192)

    def test_user_and_admin_results_are_separate_and_use_their_own_preset(self):
        result = engine.run_cleanup(home=self.home, selection=["bleachbit-user", "bleachbit-admin"])
        amounts = {row["id"]: row["bytes"] for row in result["rows"]}
        self.assertEqual(amounts, {"bleachbit-user": 5_000_000, "bleachbit-admin": 2_000_000})
        self.assertIn(CLEAN_CALL, self.calls())
        self.assertNotIn("--clean", self.calls("pkexec")[0])  # the helper decides its command itself

    def test_cancelled_or_refused_authorisation_is_never_a_success(self):
        for returncode, expected, word in ((126, "cancelled", "cancelled"), (127, "failed", "refused"),
                                           (1, "failed", "not confirmed"), (0, "failed", "not confirmed")):
            with self.subTest(returncode=returncode):
                self.admin(None, returncode)
                result = engine.run_cleanup(home=self.home, selection=["bleachbit-user", "bleachbit-admin", "kernels"],
                                            analysis={"items": [{"id": "kernels", "paths": [], "packages": ["p"]}]})
                states = self.status(result)
                self.assertEqual(states["bleachbit-admin"], expected)
                self.assertEqual(states["kernels"], expected)
                self.assertEqual(states["bleachbit-user"], "done")
                self.assertNotIn("finished", result["title"])
                self.assertFalse(result["complete"])
                row = next(row for row in result["rows"] if row["id"] == "bleachbit-admin")
                self.assertIn(word, row["detail"])
                self.assertEqual(row["bytes"], 0)

    def test_non_object_or_partial_helper_answer_is_a_failure(self):
        self.admin([])
        self.assertEqual(self.status(engine.run_cleanup(home=self.home, selection=["flatpak-system"])),
                         {"flatpak-system": "failed"})
        self.admin({"flatpak": {"returncode": 0, "output": "", "bytes": 5}})
        self.assertEqual(self.status(engine.run_cleanup(
            home=self.home, selection=["flatpak-system", "bleachbit-admin"])),
            {"flatpak-system": "done", "bleachbit-admin": "failed"})

    def test_bleachbit_failure_and_missing_total_are_failures_with_real_line_breaks(self):
        self.program("bleachbit", self.PREVIEW_FIRST + "echo boum; exit 3")
        row = engine.run_cleanup(home=self.home, selection=["bleachbit-user"])["rows"][0]
        self.assertEqual((row["status"], row["returncode"]), ("failed", 3))
        self.assertTrue(row["detail"].startswith("BleachBit returned the code 3.\n"))
        self.assertNotIn("\\n", row["detail"])
        self.program("bleachbit", self.PREVIEW_FIRST + "echo nothing; exit 0")
        self.assertEqual(engine.run_cleanup(home=self.home, selection=["bleachbit-user"])["rows"][0]["status"],
                         "failed")

    def test_missing_pkexec_is_reported_and_user_part_still_runs(self):
        (self.bin / "pkexec").unlink()
        with mock.patch.dict(os.environ, {"PATH": str(self.bin) + ":" + self._coreutils()}):
            result = engine.run_cleanup(home=self.home, selection=["bleachbit-user", "bleachbit-admin"])
        rows = {row["id"]: row for row in result["rows"]}
        self.assertIn("pkexec was not found", rows["bleachbit-admin"]["detail"])
        self.assertEqual(rows["bleachbit-user"]["status"], "done")
        self.assertEqual(result["privileged_authentications"], 0)

    def _coreutils(self):
        """cat and sh, but not the real pkexec of this computer."""
        folder = self.root / "coreutils"
        folder.mkdir()
        for name in ("cat", "sh"):
            (folder / name).symlink_to(f"/usr/bin/{name}")
        return str(folder)

    def test_apps_left_open_are_named_after_cleaning(self):
        (self.root / "clean").write_text(
            "Google Chrome cannot be cleaned because it is currently running.  Close it, and try again.\n" + self.CLEAN)
        result = engine.run_cleanup(home=self.home, selection=["bleachbit-user"])
        self.assertEqual(result["running"], ["Google Chrome"])

    def test_boxes_changed_since_the_analysis_stop_bleachbit(self):
        analysis = engine.analyse(home=self.home)
        write_preset(self.home, ["system.cache", "system.trash"])
        self.log.unlink()
        result = engine.run_cleanup(home=self.home, selection=["bleachbit-user"], analysis=analysis)
        self.assertEqual(self.status(result), {"bleachbit-user": "skipped"})
        self.assertIn("run the analysis again", result["rows"][0]["detail"])
        self.assertEqual(self.calls(), [])
        self.assertNotIn("finished", result["title"])

    def test_target_that_appeared_after_the_analysis_is_left(self):
        extensions = self.home / ".vscode/extensions"
        for name in ("a.b-1.0.0", "a.b-2.0.0"):
            (extensions / name).mkdir(parents=True)
            (extensions / name / "f").write_bytes(b"x" * 5000)
        (extensions / "extensions.json").write_text("[]")
        (extensions / ".obsolete").write_text('{"a.b-1.0.0": true}')
        analysis = engine.analyse(home=self.home)
        (extensions / ".obsolete").write_text('{"a.b-1.0.0": true, "a.b-2.0.0": true}')
        engine.run_cleanup(home=self.home, selection=["vscode-extensions"], analysis=analysis)
        self.assertFalse((extensions / "a.b-1.0.0").exists())
        self.assertTrue((extensions / "a.b-2.0.0").exists())

    def test_both_processes_are_started_then_drained_together(self):
        """A chatty administrator part must not wait for the user part to be read."""
        big = json.dumps({"bleachbit": {"returncode": 0, "output": "x" * 300_000 + "Disk space recovered: 1MB"}})
        (self.root / "admin.json").write_text(big)
        self.program("pkexec", f'cat "{self.root}/admin.json"; touch "{self.root}/admin-done"')
        self.program("bleachbit", self.PREVIEW_FIRST + f'''i=0; while [ ! -e "{self.root}/admin-done" ] && [ $i -lt 100 ]; do
            sleep 0.1; i=$((i+1)); done; [ $i -lt 100 ] || exit 9; cat "{self.root}/clean"''')
        result = engine.run_cleanup(home=self.home, selection=["bleachbit-user", "bleachbit-admin"])
        self.assertEqual(self.status(result), {"bleachbit-user": "done", "bleachbit-admin": "done"})

    def test_admin_process_that_cannot_be_stopped_is_reported(self):
        """terminate() on a root process raises PermissionError."""
        release = threading.Event()
        self.addCleanup(release.set)
        process = mock.Mock(returncode=None)
        process.communicate.side_effect = lambda: (release.wait(20), ("", None))[1]
        process.terminate.side_effect = PermissionError(1, "Operation not permitted")
        rows = engine._collect_admin(engine._Reader(process, 0.1).wait(), ["bleachbit-admin"])
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn("Time limit", rows[0]["detail"])

    def test_user_flatpak_removes_unused_components_but_never_application_data(self):
        runtime = self.home / ".local/share/flatpak/runtime/org.x"
        runtime.mkdir(parents=True)
        (runtime / "f").write_bytes(b"x" * 9000)
        size = blocks(runtime / "f")
        self.program("flatpak", f'rm "{runtime}/f"')
        row = engine.run_cleanup(home=self.home, selection=["flatpak-user"])["rows"][0]
        self.assertEqual((row["status"], row["bytes"]), ("done", size))
        self.assertEqual(self.calls("flatpak"), ["flatpak uninstall --user --unused --assumeyes --noninteractive"])

    def test_no_selection_means_the_default_lines_only(self):
        self.assertNotIn("flatpak-data", engine.default_selection())
        self.assertEqual(self.status(engine.run_cleanup(home=self.home)).get("flatpak-data"), None)


class CustomCacheTests(Sandbox):
    def test_cache_targets_are_emptied_and_sizes_are_counted(self):
        expected = 0
        folders = [".cache/mesa_shader_cache", ".npm/_cacache", ".paddlex/temp",
                   ".cache/qtshadercache-x86_64-test"]
        for relative in folders:
            cache = self.home / relative
            cache.mkdir(parents=True)
            payload = cache / "cache.bin"
            payload.write_bytes(b"x" * (1024 + len(relative)))
            expected += blocks(payload)
        result = engine.clean_custom_caches(self.home)
        self.assertEqual(result["bytes"], expected)
        self.assertFalse(result["errors"])
        for relative in folders:
            self.assertTrue((self.home / relative).is_dir())
            self.assertEqual(list((self.home / relative).iterdir()), [])

    def test_old_npm_logs_are_removed_but_recent_logs_survive(self):
        logs = self.home / ".npm/_logs"
        logs.mkdir(parents=True)
        old_log = logs / "old-debug.log"
        recent_log = logs / "recent-debug.log"
        old_log.write_bytes(b"old log data")
        recent_log.write_bytes(b"recent log")
        now = 2_000_000_000
        os.utime(old_log, (now - 40 * 86400, now - 40 * 86400))
        os.utime(recent_log, (now - 2 * 86400, now - 2 * 86400))
        engine.clean_custom_caches(self.home, now=now)
        self.assertFalse(old_log.exists())
        self.assertTrue(recent_log.exists())

    def test_symlink_inside_cache_does_not_delete_external_target(self):
        external = self.root / "external"
        external.mkdir()
        protected = external / "keep.bin"
        protected.write_bytes(b"must survive")
        cache = self.home / ".cache/mesa_shader_cache"
        cache.mkdir(parents=True)
        (cache / "external-link").symlink_to(external, target_is_directory=True)
        engine.clean_custom_caches(self.home)
        self.assertTrue(protected.exists())
        self.assertFalse((cache / "external-link").is_symlink())

    def test_symlinked_cache_path_is_refused(self):
        external = self.root / "external"
        (external / "mesa_shader_cache").mkdir(parents=True)
        protected = external / "mesa_shader_cache/keep.bin"
        protected.write_bytes(b"must survive")
        (self.home / ".cache").symlink_to(external, target_is_directory=True)
        result = engine.clean_custom_caches(self.home)
        self.assertTrue(protected.exists())
        self.assertTrue(result["errors"])
        self.assertTrue((self.home / ".cache").is_symlink())

    def test_one_obstinate_entry_does_not_stop_the_rest(self):
        """A socket and an unwritable folder stay, are named, and the others go."""
        import socket
        cache = self.home / ".cache/mesa_shader_cache"
        locked = cache / "aa"
        locked.mkdir(parents=True)
        (locked / "stuck").write_bytes(b"x")
        (cache / "zz").write_bytes(b"x" * 5000)
        with socket.socket(socket.AF_UNIX) as server:
            here = os.getcwd()
            os.chdir(cache)
            try:
                server.bind("mm.sock")
            finally:
                os.chdir(here)
            locked.chmod(0o500)
            self.addCleanup(lambda: locked.chmod(0o700) if locked.exists() else None)
            result = engine.clean_custom_caches(self.home, selection=["mesa"])
        self.assertFalse((cache / "zz").exists())
        self.assertTrue((cache / "mm.sock").exists())
        self.assertTrue((locked / "stuck").exists() or os.geteuid() == 0)
        self.assertIn("socket or special file", result["details"][0]["detail"])
        if os.geteuid():
            self.assertIn("mesa_shader_cache/aa/stuck", result["details"][0]["detail"])

    def test_size_is_the_disk_space_really_given_back(self):
        cache = self.home / ".cache/mesa_shader_cache"
        cache.mkdir(parents=True)
        with open(cache / "sparse", "wb") as output:
            output.truncate(500_000_000)
        (cache / "shared").write_bytes(b"x" * 9000)
        os.link(cache / "shared", self.home / "still-here")
        measured = cleanup_targets.examine(cleanup_targets.TARGETS[0], cleanup_targets.Context(self.home))
        self.assertEqual(measured["bytes"], 0)
        self.assertEqual(engine.clean_custom_caches(self.home)["bytes"], 0)


class PrivilegedHelperTests(Sandbox):
    """The administrator helper, run here as the current user on fake programs."""

    def setUp(self):
        super().setUp()
        self.program("apt-get", 'exit 0')
        owner = os.stat(self.bin / "bleachbit").st_uid
        real = os.stat
        for patch in (
            mock.patch.object(privileged_cleanup, "BLEACHBIT", str(self.bin / "bleachbit")),
            mock.patch.object(privileged_cleanup, "FLATPAK", str(self.bin / "flatpak")),
            mock.patch.object(privileged_cleanup, "FLATPAK_REPO", str(self.home)),
            mock.patch.object(privileged_cleanup, "administrator_home", return_value=str(self.home)),
            mock.patch.object(privileged_cleanup, "every_home", return_value=[str(self.home)]),
            mock.patch.object(privileged_cleanup.os, "geteuid", return_value=0),
            mock.patch.object(privileged_cleanup.os, "stat", side_effect=lambda path, *a, **k: (
                mock.Mock(st_uid=owner) if path == "/usr" else real(path, *a, **k))),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, *arguments):
        with mock.patch("builtins.print") as output:
            self.assertEqual(privileged_cleanup.main(list(arguments)), 0)
        return json.loads(output.call_args.args[0])

    def test_only_requested_tasks_run_with_fixed_commands_and_never_delete_data(self):
        self.assertEqual(self.answer("--tasks", "bleachbit")["bleachbit"]["returncode"], 0)
        self.assertEqual(self.calls(), [PREVIEW_CALL, CLEAN_CALL])
        self.answer("--tasks", "flatpak")
        self.assertEqual(self.calls("flatpak"),
                         ["flatpak uninstall --system --unused --assumeyes --noninteractive"])

    def test_unknown_task_or_package_is_refused(self):
        for arguments in (["--tasks", "shell"], ["--tasks", "kernels", "--kernel-packages", "bash"],
                          ["--tasks", "kernels", "--kernel-packages", "linux-image-6.1.0-1-generic"],
                          ["--tasks", "bleachbit", "/bin/sh"]):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit), \
                    mock.patch("sys.stderr"):
                privileged_cleanup.main(arguments)
        self.assertEqual(self.calls(), [])

    def test_helper_refuses_to_run_without_administrator_rights(self):
        with mock.patch.object(privileged_cleanup.os, "geteuid", return_value=1000), mock.patch("sys.stderr"), \
                self.assertRaises(SystemExit):
            privileged_cleanup.main(["--tasks", "bleachbit"])
        self.assertEqual(self.calls(), [])

    def test_program_writable_by_others_is_not_run(self):
        (self.bin / "bleachbit").chmod(0o777)
        self.assertTrue(self.answer("--tasks", "bleachbit")["bleachbit"]["skipped"])
        self.assertEqual(self.calls(), [])

    def test_bleachbit_absent_from_usr_bin_names_the_package_to_install(self):
        """An AppImage is found by the user line only: the helper starts /usr/bin/bleachbit and nothing else."""
        (self.bin / "bleachbit").unlink()
        found = self.answer("--tasks", "bleachbit")["bleachbit"]
        self.assertTrue(found["skipped"])
        self.assertIn("not found in /usr/bin", found["output"])
        self.assertIn("not the AppImage", found["output"])

    def test_root_preset_that_would_erase_chrome_is_not_run(self):
        write_preset(self.home, ["system.cache", "google_chrome.cookies"])
        found = self.answer("--tasks", "bleachbit,flatpak")
        self.assertTrue(found["bleachbit"]["skipped"])
        self.assertIn("Google Chrome → Cookies", found["bleachbit"]["output"])
        self.assertEqual(found["flatpak"]["returncode"], 0)  # the other lines remain available
        self.assertEqual(self.calls("bleachbit"), [])

    def test_root_preview_that_reaches_a_chrome_profile_is_not_run(self):
        """The helper runs BleachBit's preview itself, as root, inside the same single authorisation."""
        other = self.root / "alice/.config/google-chrome/Default"
        other.mkdir(parents=True)
        (other / "Login Data").write_text("db")
        (self.root / "preview").write_text(
            f"Delete 1kB {other}/Login Data\nDisk space to be recovered: 1kB\nFiles to be deleted: 1\n")
        with mock.patch.object(privileged_cleanup, "every_home", return_value=[str(self.home), str(self.root / "alice")]):
            found = self.answer("--tasks", "bleachbit,flatpak")
        self.assertTrue(found["bleachbit"]["skipped"])
        self.assertIn("protect Google Chrome", found["bleachbit"]["output"])
        self.assertEqual(found["flatpak"]["returncode"], 0)
        self.assertEqual(self.calls("bleachbit"), [PREVIEW_CALL])

    def test_root_relative_path_is_taken_from_slash(self):
        """The helper starts BleachBit in "/": a relative path is checked from there, statically and in the
        preview."""
        other = self.root / "alice/.config/google-chrome/Default"
        other.mkdir(parents=True)
        (other / "Cookies").write_text("db")
        relative = str(other / "Cookies").lstrip("/")
        folder = self.home / ".config/bleachbit/cleaners"
        folder.mkdir(parents=True)
        (folder / "mine.xml").write_text(
            '<?xml version="1.0"?><cleaner id="mine"><label>Mine</label><option id="o"><label>O</label>'
            f'<action command="delete" search="file" path="{relative}"/></option></cleaner>')
        write_preset(self.home, ["mine.o"])
        here = os.getcwd()
        os.chdir(self.home)  # pkexec starts the helper in root's home, not in "/"
        self.addCleanup(os.chdir, here)
        homes = [str(self.home), str(self.root / "alice")]
        with mock.patch.object(privileged_cleanup, "every_home", return_value=homes):
            found = self.answer("--tasks", "bleachbit")
            self.assertTrue(found["bleachbit"]["skipped"])
            self.assertIn("personal cleaner Mine → O", found["bleachbit"]["output"])
            self.assertEqual(self.calls("bleachbit"), [])
            # a preset that looks harmless, whose root preview prints the relative path
            write_preset(self.home, ["system.cache"])
            (self.root / "preview").write_text(
                f"Delete 4.1kB {relative}\nDisk space to be recovered: 4.1kB\nFiles to be deleted: 1\n")
            found = self.answer("--tasks", "bleachbit")
        self.assertTrue(found["bleachbit"]["skipped"])
        self.assertIn("according to its own preview", found["bleachbit"]["output"])
        self.assertEqual(self.calls("bleachbit"), [PREVIEW_CALL])
        self.assertEqual(privileged_cleanup.WORKING_FOLDER, "/")

    def test_root_forced_language_is_named_for_the_administrator_profile(self):
        write_preset(self.home, ["system.cache"], "auto_detect_lang = False\nforced_language = de\n")
        (self.root / "preview").write_text("Löschen 4,1kB /var/cache/x\nSpeicherplatz: 4,1kB\n")
        found = self.answer("--tasks", "bleachbit")
        self.assertTrue(found["bleachbit"]["skipped"])
        self.assertIn("BleachBit is set to a fixed language (de)", found["bleachbit"]["output"])
        self.assertIn("In BleachBit started as administrator", found["bleachbit"]["output"])
        self.assertEqual(self.calls("bleachbit"), [PREVIEW_CALL])

    def test_root_older_bleachbit_is_refused_before_its_preview(self):
        (self.root / "version").write_text("BleachBit version 4.6.0\n")
        found = self.answer("--tasks", "bleachbit")
        self.assertTrue(found["bleachbit"]["skipped"])
        self.assertIn("BleachBit 4.6.0 is installed", found["bleachbit"]["output"])
        self.assertIn("for the administrator line", found["bleachbit"]["output"])
        self.assertEqual(self.calls("bleachbit"), [])

    def test_root_english_variant_is_cleaned(self):
        write_preset(self.home, ["system.cache"], "auto_detect_lang = False\nforced_language = en_GB\n")
        found = self.answer("--tasks", "bleachbit")
        self.assertFalse(found["bleachbit"].get("skipped"))
        self.assertEqual(self.calls("bleachbit"), [PREVIEW_CALL, CLEAN_CALL])

    def test_environment_is_not_inherited(self):
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/evil", "LD_PRELOAD": "/evil", "XDG_CONFIG_HOME": "/evil",
                                          "PKEXEC_UID": "1000"}):
            found = privileged_cleanup.environment()
        self.assertEqual(found["HOME"], str(self.home))
        self.assertEqual(found["PKEXEC_UID"], "1000")
        self.assertFalse([value for value in found.values() if "/evil" in value or str(self.bin) in value])


def fake_kernel_find(details=None, **_options):
    if details is not None:
        details.update(summary="1 package of 1 old kernel (6.1)", detail="Versions removed: 6.1.0-1.")
    return {"linux-headers-6.1.0-1": 3000}


class FakePackages:
    """dpkg-query and apt-get answers for a synthetic computer."""

    def __init__(self, packages, simulation=None):
        self.packages, self.simulation, self.calls = dict(packages), simulation, []

    def __call__(self, command, **_options):
        self.calls.append(command)
        if command[0] == kernel_leftovers.DPKG_QUERY:
            text = "".join(f"installed\t{name}\t100\t{needs}\n" for name, needs in self.packages.items())
            return mock.Mock(returncode=0, stdout=text, stderr="")
        names = command[command.index("--") + 1:]
        if "-s" in command:
            lines = self.simulation or [f"Remv {name} [1]" for name in names]
            return mock.Mock(returncode=0, stdout="\n".join(lines), stderr="")
        for name in names:
            self.packages.pop(name, None)
        return mock.Mock(returncode=0, stdout="", stderr="")


class KernelLeftoverTests(unittest.TestCase):
    RUNNING = "6.17.0-20-generic"
    PACKAGES = {
        "linux-image-6.17.0-20-generic": "", "linux-headers-6.17.0-20-generic": "linux-headers-6.17.0-20",
        "linux-headers-6.17.0-20": "", "linux-tools-6.17.0-20-generic": "", "linux-modules-6.17.0-20-generic": "",
        "linux-image-7.0.0-44-generic": "", "linux-headers-7.0.0-44-generic": "",
        "linux-generic": "linux-headers-generic", "linux-headers-generic": "linux-headers-6.9.0-3-generic",
        "linux-headers-6.9.0-3-generic": "linux-headers-6.9.0-3", "linux-headers-6.9.0-3": "",
        "linux-headers-6.8.0-45-generic": "linux-headers-6.8.0-45 (= 1), libc6", "linux-headers-6.8.0-45": "",
        "linux-hwe-6.11-tools-6.11.0-9": "", "linux-tools-common": "", "linux-libc-dev": "", "linux-firmware": "",
        "linux-sound-base": "", "bash": "",
    }
    SUPERFLUOUS = ["linux-headers-6.8.0-45", "linux-headers-6.8.0-45-generic", "linux-hwe-6.11-tools-6.11.0-9"]

    def test_only_versions_without_kernel_and_without_need_are_chosen(self):
        fake = FakePackages(self.PACKAGES)
        self.assertEqual(sorted(kernel_leftovers.find(fake, self.RUNNING, set())), self.SUPERFLUOUS)

    def test_line_says_how_many_packages_which_kernels_and_what_stays(self):
        """The line itself names the versions removed and the kernels kept."""
        details = {}
        found = kernel_leftovers.find(FakePackages(self.PACKAGES), self.RUNNING, set(), details)
        self.assertEqual(len(found), 3)
        self.assertEqual(details["summary"], "3 packages of 2 old kernels (6.8, 6.11); kept: 6.17.0-20, "
                                             "running and 7.0.0-44, the most recent")
        self.assertIn("Versions removed: 6.8.0-45, 6.11.0-9.", details["detail"])
        self.assertIn("Kernels kept, with all their packages: 7.0.0-44, 6.17.0-20 (running: 6.17.0-20).",
                      details["detail"])
        line, _ = kernel_leftovers.describe(found, {"linux-image-6.17.0-20-generic": {}}, self.RUNNING, {"6.1.0-1"})
        self.assertTrue(line.endswith("kept: 6.17.0-20, running and the most recent"))

    def test_running_kernel_is_kept_even_when_its_package_is_gone(self):
        packages = {name: needs for name, needs in self.PACKAGES.items() if name != "linux-image-6.17.0-20-generic"}
        found = kernel_leftovers.find(FakePackages(packages), self.RUNNING, set())
        self.assertFalse([name for name in found if "6.17.0-20" in name])
        self.assertEqual(kernel_leftovers.find(FakePackages(packages), "unknown", set()), {})

    def test_kernel_present_in_boot_without_package_is_kept(self):
        self.assertEqual(sorted(kernel_leftovers.find(FakePackages(self.PACKAGES), self.RUNNING, {"6.8.0-45"})),
                         ["linux-hwe-6.11-tools-6.11.0-9"])

    def test_simulation_that_touches_anything_else_refuses_everything(self):
        for extra in ("Remv linux-generic [1]", "Inst linux-image-7.1.0-1-generic (1)", "Purg bash [5]"):
            fake = FakePackages(self.PACKAGES, [f"Remv {name} [1]" for name in self.SUPERFLUOUS] + [extra])
            with self.subTest(extra=extra), self.assertRaisesRegex(RuntimeError, "nothing was removed"):
                kernel_leftovers.remove(self.SUPERFLUOUS, fake, self.RUNNING, set())
            self.assertFalse([call for call in fake.calls if call[0] == kernel_leftovers.APT_GET and "-s" not in call])

    def test_administrator_side_does_not_trust_the_approved_list(self):
        fake = FakePackages(self.PACKAGES)
        found = kernel_leftovers.remove(
            ["linux-headers-6.8.0-45-generic", "linux-headers-6.17.0-20-generic", "bash"], fake, self.RUNNING, set())
        # …-45 alone was not approved: it stays.
        self.assertEqual(found["removed"], ["linux-headers-6.8.0-45-generic"])
        self.assertIn("linux-headers-6.17.0-20-generic", fake.packages)
        self.assertIn("bash", fake.packages)
        self.assertIn("linux-headers-6.8.0-45", fake.packages)
        self.assertEqual(found["bytes"], 100 * 1024)


    def test_package_removed_by_someone_else_is_reported_as_already_gone(self):
        """Approved, then removed by Update Manager or apt autoremove: not “kept”."""
        packages = {name: needs for name, needs in self.PACKAGES.items() if name != "linux-hwe-6.11-tools-6.11.0-9"}
        fake = FakePackages(packages)
        found = kernel_leftovers.remove(self.SUPERFLUOUS + ["linux-headers-6.17.0-20"], fake, self.RUNNING, set())
        self.assertEqual(found["removed"], ["linux-headers-6.8.0-45", "linux-headers-6.8.0-45-generic"])
        self.assertIn("Already removed, no longer installed: linux-hwe-6.11-tools-6.11.0-9", found["output"])
        self.assertIn("Kept, because it is needed again: linux-headers-6.17.0-20", found["output"])
        self.assertNotIn("linux-hwe-6.11-tools-6.11.0-9", found["output"].split("Kept")[-1])
        gone = kernel_leftovers.remove(["linux-hwe-6.11-tools-6.11.0-9"], FakePackages(packages), self.RUNNING, set())
        self.assertEqual(gone["output"], "No package removed.\nAlready removed, no longer installed: linux-hwe-6.11-tools-6.11.0-9")

if __name__ == "__main__":
    unittest.main()
