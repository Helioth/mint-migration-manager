"""What the window really does, on a virtual screen (never the user's display)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from version import APP_VERSION  # noqa: E402


def stop_group(process):
    """Stop xvfb-run, its Xvfb and the driver together."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.communicate(timeout=10)
            break
        except subprocess.TimeoutExpired:
            continue


class StopGroupTests(unittest.TestCase):
    def test_a_timed_out_run_leaves_no_process_behind(self):
        """A killed xvfb-run left its Xvfb orphaned; the whole group is stopped now."""
        process = subprocess.Popen(["sh", "-c", "sleep 60 & sleep 60"], start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stop_group(process)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.killpg(process.pid, 0)


@unittest.skipUnless(shutil.which("xvfb-run"), "xvfb-run absent")
class WindowBehaviourTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve() / "home"
            home.mkdir()
            environment = {"HOME": str(home), "MMM_GUI_TEST_HOME": str(home), "PATH": "/usr/bin:/bin",
                           "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "NO_AT_BRIDGE": "1",
                           "GSETTINGS_BACKEND": "memory"}
            # Own process group: on a timeout, Xvfb is stopped with xvfb-run instead of left orphaned.
            process = subprocess.Popen(
                ["xvfb-run", "-a", "-s", "-screen 0 1366x768x24", sys.executable,
                 str(Path(__file__).with_name("gui_driver.py"))],
                env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True)
            try:
                stdout, stderr = process.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                stop_group(process)
                raise
        lines = [line for line in stdout.splitlines() if line.startswith("FACTS=")]
        if not lines:
            raise AssertionError(stderr[-3000:])
        cls.facts = json.loads(lines[0][6:])

    def test_window_fits_on_a_768_pixel_screen(self):
        self.assertLessEqual(self.facts["minimum_height"], 700)
        self.assertLessEqual(self.facts["minimum_width"], 950)

    def test_window_fits_a_1024_by_600_screen_and_says_the_page_scrolls(self):
        """600 pixels minus a 40-pixel panel; the status row stays visible."""
        small = self.facts["small_screen"]
        self.assertLessEqual(self.facts["minimum_height"], 560)
        self.assertLessEqual(small["height"], 560)
        self.assertLessEqual(small["status_bottom"], small["height"])
        self.assertTrue(small["scroll_bar_always_drawn"])
        self.assertEqual(small["pages_always_drawn"], [True, True, True])
        self.assertGreater(small["hidden_below"], 24)
        self.assertTrue(small["hint_shown"])
        self.assertFalse(small["hint_after_scrolling"])

    def test_the_scroll_hint_covers_nothing_and_goes_away_once_the_page_was_scrolled(self):
        """The hint hid the chosen destination; it now sits in the free end of the tab row."""
        small = self.facts["small_screen"]
        self.assertTrue(small["hint_shown"])
        self.assertEqual(small["hint_covers"], [])
        self.assertFalse(small["hint_on_cleanup_tab"])
        self.assertTrue(small["hint_back_on_create_tab"])
        self.assertFalse(small["hint_after_scrolling"])
        self.assertFalse(small["hint_after_scrolling_back_up"])

    def test_not_included_shows_small_items_grouped_by_reason(self):
        """131 of the 186 lines were under 1 MB; they are one line per reason, which
        opens on the items."""
        rows = self.facts["not_included_rows"]
        self.assertEqual([row[0] for row in rows], ["~/.cache/big", "/timeshift", "3 small items (less than 1 MB each)",
                                                    "1 small item (less than 1 MB each)"])
        self.assertEqual(rows[2][1:3], ["30.0 KB", "cache of an application, made again automatically"])
        self.assertEqual(rows[2][3], [[f"~/.cache/small{index}", "10.0 KB"] for index in range(3)])
        self.assertEqual(rows[3][3], [["~/p/__pycache__", "2.0 KB"]])
        self.assertEqual([row[3] for row in rows[:2]], [[], []])

    def test_a_click_on_the_scroll_hint_brings_the_data_choices_into_view(self):
        """The hint looked like a button and did nothing; a click now scrolls the page
        down to “Data to transfer”, and the hint goes away."""
        small = self.facts["small_screen"]
        self.assertTrue(small["hint_is_button"])
        self.assertTrue(small["hint_shown_again"])
        self.assertEqual(small["hint_click"], {"scrolled": True, "frame_in_view": True, "hint_after": False})

    def test_analysis_deletes_nothing_and_cleaning_needs_a_confirmation(self):
        self.assertFalse(self.facts["clean_enabled_before_analysis"])
        self.assertEqual(self.facts["runs_after_analysis"], 0)
        self.assertEqual(self.facts["runs_after_refusal"], 0)
        self.assertEqual(self.facts["runs"], [["bleachbit-user", "bleachbit-admin"]])
        self.assertFalse(self.facts["clean_enabled_after"])

    def test_table_shows_size_state_and_default_ticks(self):
        rows = self.facts["analysed"]
        self.assertEqual(rows["bleachbit-user"], [True, "10.0 MB", "detail"])
        self.assertEqual(rows["bleachbit-admin"][1], "after cleanup")
        self.assertEqual(rows["vscode-caches"][0], False)
        self.assertIn("VS Code is open", rows["vscode-caches"][2])
        self.assertEqual(rows["flatpak-data"][0], False)
        self.assertEqual(self.facts["total"], "Selection: 10.0 MB + sizes known after the cleanup")
        self.assertIn("Firefox", self.facts["analysis_summary"])

    def test_confirmation_names_wanted_erasures_and_chrome_protection(self):
        body = self.facts["confirmation"][1]
        self.assertIn("trash emptied", body)
        self.assertIn("Google Chrome keeps its passwords, cookies and sessions", body)
        self.assertIn("Firefox", body)
        self.assertIn("administrator authorisation", body)

    def test_kernel_line_is_spelled_out_in_the_confirmation(self):
        self.assertIn("• Headers and tools of old kernels: 43 packages of 15 old kernels (6.14, 6.17, 7.0); "
                      "kept: 7.0.0-44, running and the most recent", self.facts["kernel_confirmation"])

    def test_cancelled_administrator_part_is_not_announced_as_done(self):
        title, body, error = self.facts["cleanup_popup"]
        self.assertEqual(title, "Cleanup incomplete: administrator authorisation cancelled")
        self.assertTrue(error)
        self.assertIn("BleachBit (administrator): cancelled", body)
        self.assertIn("Still open, therefore left aside by BleachBit: Firefox", body)
        rows = self.facts["cleaned"]
        self.assertEqual(rows["bleachbit-user"][1:], ["1.0 MB", "Done"])
        self.assertTrue(rows["bleachbit-admin"][2].startswith("Cancelled"))
        self.assertEqual(rows["mesa"][2], "Not selected")

    def test_copy_remarks_are_named_for_what_they_are(self):
        body = self.facts["backup_popup"][1]
        self.assertIn("2 relative links converted to absolute links", body)
        self.assertNotIn("lecture impossible", body)
        self.assertIn("Not included: 4 items", body)

    def test_update_outcomes_have_their_own_title_and_only_an_install_offers_a_restart(self):
        self.assertEqual(self.facts["update_up_to_date"][0], "Already up to date")
        self.assertFalse(self.facts["update_up_to_date"][2])
        self.assertFalse(self.facts["banner_after_up_to_date"])
        self.assertEqual(self.facts["update_impossible"][0], "Update impossible")
        self.assertTrue(self.facts["update_impossible"][2])
        title, body, buttons = self.facts["update_installed"]
        self.assertEqual(title, "Update installed")
        self.assertEqual(buttons, ["Later", "Restart now"])
        self.assertEqual(self.facts["restarts_after_later"], 0)
        self.assertEqual(self.facts["banner"], [True, f"Version 9.9.9 installed: the version {APP_VERSION} keeps "
                                                      "running until the application is restarted."])
        for text in (f"Already up to date — Version {APP_VERSION}, checked", "Update impossible — No network connection",
                     f"Update installed — Version {APP_VERSION} → 9.9.9"):
            self.assertIn(text, self.facts["update_log"])

    def test_restart_waits_for_running_work_then_starts_the_same_program(self):
        self.assertEqual(self.facts["restart_while_busy"], ["Restart impossible for the moment", 0])
        self.assertEqual(self.facts["restart"][:2], self.facts["script"])

    def test_open_browser_is_named_before_creation_and_its_changed_files_after(self):
        """Ask first; “Cancel” is the default; “Try again” checks again; going on names the files."""
        title, body, buttons = self.facts["open_question"]
        self.assertEqual(title, "Close first: Google Chrome")
        self.assertIn("passwords, cookies, sessions", body)
        self.assertIn("“Create anyway”: these databases may be copied in an unusable state", body)
        self.assertEqual(buttons, ["Cancel", "Try again", "Create anyway"])
        self.assertEqual((self.facts["open_cancel_started"], self.facts["open_questions_on_cancel"]), (0, 1))
        self.assertEqual(self.facts["open_retry"], ["Close first: Google Chrome", "Create a copy without encryption?"])
        self.assertEqual(self.facts["open_anyway_question"][0], "Close first: Google Chrome, Thunderbird")
        title, body, error = self.facts["changed_popup"]
        self.assertEqual(title, "Package created, to be done again for Google Chrome")
        self.assertTrue(error)
        self.assertIn("integrity of the archive checked, except for these files copied while they were changing", body)
        self.assertIn("• Google Chrome: Default/Cookies, Default/Login Data", body)
        self.assertNotIn("integrity checked.", body)
        self.assertIn("To be done again: Google Chrome changed files during the copy", self.facts["changed_line"])
        self.assertIn("Creation requested while Google Chrome, Thunderbird are open.", self.facts["changed_log"])
        self.assertIn("• Google Chrome: Default/Cookies", self.facts["changed_log"])

    def test_a_package_without_a_chosen_data_is_never_announced_as_a_success(self):
        title, body, error = self.facts["incomplete_popup"]
        self.assertEqual((title, error), ("Package created, but incomplete", True))
        self.assertIn("2 chosen items are missing or damaged in this package", body)
        self.assertIn("• disk of the VM win11: reading refused (/images/win11.qcow2)", body)
        self.assertIn("Keep this computer as it is", body)
        self.assertTrue(self.facts["incomplete_line"].startswith("INCOMPLETE package: 2 chosen item(s)"))

    def test_an_unanswered_question_is_said_before_and_after_the_creation(self):
        said = "without an answer for: Flatpak applications (flatpak: no answer within 60 s)"
        self.assertIn(said, self.facts["incomplete_confirmation"])
        self.assertIn(said, self.facts["incomplete_popup"][1])
        self.assertNotIn("without an answer for", self.facts["open_anyway_question"][1] + self.facts["backup_popup"][1])

    def test_a_container_left_down_is_never_hidden_behind_a_sound_package(self):
        (title, body, error), line = self.facts["container_popup"]
        self.assertEqual((title, error), ("Package created, Docker container to be started again", True))
        self.assertIn("• base: port is already allocated\nTo start again: docker start base", body)
        self.assertIn("integrity checked.", body)
        self.assertIn("Package created and checked", line)
        self.assertIn("docker start base", line)
        title, body, error = self.facts["container_cancelled"]
        self.assertEqual((title, error), ("Creation cancelled, Docker container to be started again", True))
        self.assertIn("docker start base", body)

    def test_a_system_without_apt_is_told_before_the_window_opens(self):
        refused, accepted, question = self.facts["without_apt"]
        self.assertEqual((refused, accepted), (False, True))
        self.assertEqual(question[0][0], "This system does not use APT")
        self.assertIn("the list of the software of the distribution will be empty", question[0][1])
        self.assertEqual(question[0][2], ["Quit", "Continue all the same"])

    def test_a_name_that_is_not_utf8_is_shown(self):
        self.assertEqual(self.facts["odd_name"], [["~/caf\\udce9", "3.0 MB",
                                                   "cache of an application, made again automatically", []]])

    def test_an_analysis_that_cannot_be_saved_is_kept_and_said(self):
        self.assertEqual(self.facts["unsaved_analysis"], [[[None, 1, True]], True])

    def test_closing_or_cancelling_is_confirmed_and_clean(self):
        self.assertTrue(self.facts["open_after_refused_close"])
        self.assertTrue(self.facts["cancel_button_visible"])
        self.assertFalse(self.facts["cancelled_after_refusal"])
        self.assertTrue(self.facts["stopped"])
        self.assertIn("Creation cancelled", self.facts["cancel_text"])
        self.assertEqual(self.facts["popups_after_cancel"], 0)
        self.assertTrue(self.facts["closed_after_cancelling"])


if __name__ == "__main__":
    unittest.main()
