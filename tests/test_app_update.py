"""The update button says plainly what happened, with a local bare repository as GitHub."""
import os
import shutil
import socket
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import app_update

RAW_GIT_WORDS = ("fatal", "hint", "Fast-forward", "Updating", "Already", "error:", "files changed",
                 "Restart the application if")


def no_network(host, port):
    raise socket.gaierror(-3, "no network")


@unittest.skipUnless(shutil.which("git"), "git absent")
class UpdateOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name).resolve()
        (base / "gitconfig").write_text("[user]\n\temail = t@example.invalid\n\tname = test\n"
                                        "[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n")
        # Never the user's own git settings.
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(base / "gitconfig"),
                                               "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(base)})
        patcher.start()
        self.addCleanup(patcher.stop)
        source = base / "source"
        source.mkdir()
        self.write(source, "version.py", 'APP_VERSION = "0.7.0"\n')
        self.write(source, "CHANGELOG.md", "# Changelog\n\n## Version 0.7.0 — 2026-01-01\n\n- old\n")
        self.write(source, "engine.py", "x = 0\n")
        self.write(source, ".gitignore", "__pycache__/\n")
        self.git(source, "init", "-q")
        self.git(source, "add", "-A")
        self.git(source, "commit", "-qm", "v1")
        self.origin = base / "origin.git"
        self.git(base, "clone", "-q", "--bare", str(source), str(self.origin))
        self.installed = base / "installed"
        self.developer = base / "developer"
        self.git(base, "clone", "-q", str(self.origin), str(self.installed))
        self.git(base, "clone", "-q", str(self.origin), str(self.developer))

    @staticmethod
    def write(folder, name, text, append=False):
        path = Path(folder, name)
        with path.open("a" if append else "w", encoding="utf-8") as stream:
            stream.write(text)

    @staticmethod
    def git(folder, *arguments):
        subprocess.run(["git", "-C", str(folder), *arguments], check=True, capture_output=True)

    def head(self):
        return subprocess.run(["git", "-C", str(self.installed), "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()

    def publish(self, version=None, notes=(), name="engine.py"):
        if version:
            self.write(self.developer, "version.py", f'APP_VERSION = "{version}"\n')
            history = Path(self.developer, "CHANGELOG.md").read_text(encoding="utf-8")
            section = f"## Version {version} — 2026-01-02\n\n" + "".join(f"- {note}\n" for note in notes) + "\n"
            self.write(self.developer, "CHANGELOG.md",
                       history.replace("## Version", section + "## Version", 1))
        self.write(self.developer, name, "y = 1\n", append=True)
        self.git(self.developer, "commit", "-qam", "publication")
        self.git(self.developer, "push", "-q", "origin", "main")

    def check(self, running="0.7.0", **options):
        options.setdefault("now", lambda: datetime(2026, 12, 21, 10, 5))
        outcome = app_update.check_and_update(self.installed, running, **options)
        for word in RAW_GIT_WORDS:
            self.assertNotIn(word, outcome["body"])
        return outcome

    def assertNothingChanged(self, outcome, head):
        self.assertEqual(outcome["kind"], app_update.IMPOSSIBLE)
        self.assertEqual(outcome["title"], "Update impossible")
        self.assertIn("Nothing was changed.", outcome["body"])
        self.assertEqual(self.head(), head)

    def test_already_up_to_date_gives_the_version_and_the_time(self):
        outcome = self.check()
        self.assertEqual((outcome["kind"], outcome["title"]), (app_update.UP_TO_DATE, "Already up to date"))
        self.assertIn("Version 0.7.0, checked on 2026-12-21 at 10:05", outcome["body"])
        self.assertNotIn("restart", outcome["body"].lower())

    def test_installed_update_names_both_versions_the_changes_and_the_notes(self):
        self.publish("0.7.1", ["First new feature.", "Second.", "Third.", "Fourth."])
        self.publish()
        outcome = self.check()
        self.assertEqual((outcome["kind"], outcome["title"]), (app_update.INSTALLED, "Update installed"))
        self.assertEqual((outcome["before"], outcome["after"]), ("0.7.0", "0.7.1"))
        self.assertIn("Version 0.7.0 → 0.7.1: 2 changes installed (3 files).", outcome["body"])
        self.assertIn("• First new feature.", outcome["body"])
        self.assertNotIn("Fourth", outcome["body"])
        self.assertIn("Version 0.7.0 keeps running until the application is restarted", outcome["body"])
        self.assertEqual(app_update.file_version(self.installed), "0.7.1")
        self.assertEqual(self.check(running="0.7.0")["kind"], app_update.UP_TO_DATE)

    def test_up_to_date_after_an_install_without_restart_says_so(self):
        self.publish("0.7.1", ["n"])
        self.check()
        body = self.check(running="0.7.0")["body"]
        self.assertIn("Version 0.7.0 is still running: restart the application to use 0.7.1.", body)

    def test_new_version_without_notes_is_said(self):
        self.publish()
        self.write(self.developer, "version.py", 'APP_VERSION = "0.8.0"\n')
        self.git(self.developer, "commit", "-qam", "v")
        self.git(self.developer, "push", "-q", "origin", "main")
        self.assertIn("The version history does not describe 0.8.0 yet.", self.check()["body"])

    def test_same_version_number_is_explained(self):
        self.publish()
        outcome = self.check()
        self.assertEqual(outcome["kind"], app_update.INSTALLED)
        self.assertIn("Version 0.7.0 → 0.7.0: 1 change installed (1 file).", outcome["body"])
        self.assertIn("The version number does not change", outcome["body"])

    def test_versions_that_cannot_be_read_are_not_called_unchanged(self):
        """An old copy without version.py gave “Version unknown → unknown … does not change”."""
        self.git(self.developer, "rm", "-q", "version.py")
        self.git(self.developer, "commit", "-qm", "without version")
        self.git(self.developer, "push", "-q", "origin", "main")
        body = self.check()["body"]
        self.assertIn("Version 0.7.0 → unknown", body)
        self.assertIn("The number of the new version could not be read in its files.", body)
        self.assertNotIn("does not change", body)

    def test_local_changes_are_named_and_kept(self):
        self.publish("0.7.1", ["n"])
        head = self.head()
        self.write(self.installed, "engine.py", "# mine\n", append=True)
        self.write(self.installed, "notes.txt", "a")
        outcome = self.check()
        self.assertNothingChanged(outcome, head)
        self.assertIn("engine.py (modified), notes.txt (added)", outcome["body"])
        self.assertIn("GitHub has 1 change to install.", outcome["body"])
        self.assertIn("stash --include-untracked", outcome["body"])
        self.assertIn("# mine", Path(self.installed, "engine.py").read_text())

    def test_local_change_without_anything_new_on_github(self):
        Path(self.installed, "engine.py").unlink()
        outcome = self.check()
        self.assertNothingChanged(outcome, self.head())
        self.assertIn("engine.py (deleted)", outcome["body"])
        self.assertIn("GitHub has no more recent version.", outcome["body"])

    def test_copy_ahead_of_github_is_not_called_up_to_date(self):
        self.write(self.installed, "engine.py", "z = 2\n", append=True)
        self.git(self.installed, "commit", "-qam", "local")
        outcome = self.check()
        self.assertNothingChanged(outcome, self.head())
        self.assertIn("ahead of GitHub: 1 change ", outcome["body"])

    def test_diverged_copy_is_left_alone(self):
        self.publish("0.7.1", ["n"])
        self.write(self.installed, "version.py", "# local\n", append=True)
        self.git(self.installed, "commit", "-qam", "local")
        head = self.head()
        outcome = self.check()
        self.assertNothingChanged(outcome, head)
        self.assertIn("(1 change here, 1 change on GitHub)", outcome["body"])

    def test_no_network(self):
        self.git(self.installed, "remote", "set-url", "origin", "https://github.invalid/account/repository.git")
        outcome = self.check(resolve=no_network)
        self.assertNothingChanged(outcome, self.head())
        self.assertIn("No network connection: github.invalid cannot be reached.", outcome["body"])

    def test_host_reached_but_repository_refused(self):
        self.git(self.installed, "remote", "set-url", "origin", "https://github.invalid/account/repository.git")
        outcome = self.check(resolve=lambda host, port: [])
        self.assertNothingChanged(outcome, self.head())
        self.assertIn("github.invalid refused the request", outcome["body"])

    def test_no_origin(self):
        self.git(self.installed, "remote", "remove", "origin")
        outcome = self.check()
        self.assertNothingChanged(outcome, self.head())
        self.assertIn("No GitHub repository is linked to this copy", outcome["body"])

    def test_not_a_git_copy(self):
        shutil.rmtree(self.installed / ".git")
        outcome = self.check()
        self.assertEqual(outcome["kind"], app_update.IMPOSSIBLE)
        self.assertIn("is not a git copy of the program", outcome["body"])
        self.assertIn("Nothing was changed.", outcome["body"])

    def test_detached_copy(self):
        self.git(self.installed, "checkout", "-q", "--detach")
        outcome = self.check()
        self.assertNothingChanged(outcome, self.head())
        self.assertIn("is on no branch", outcome["body"])

    def test_git_missing_or_too_slow(self):
        def missing(*_a, **_k):
            raise FileNotFoundError("git")

        def slow(arguments, **_k):
            raise subprocess.TimeoutExpired(arguments, 90)

        self.assertIn("sudo apt install git", self.check(run=missing)["body"])
        self.assertIn("git did not answer in time", self.check(run=slow)["body"])

    def test_failed_install_changes_nothing_and_says_so(self):
        self.publish("0.7.1", ["n"])
        head = self.head()

        def refuse_merge(arguments, **options):
            if "merge" in arguments:
                return subprocess.CompletedProcess(arguments, 1, "", "")
            return subprocess.run(arguments, **options)

        outcome = self.check(run=refuse_merge)
        self.assertNothingChanged(outcome, head)
        self.assertIn("The installation failed", outcome["body"])
        self.assertEqual(app_update.file_version(self.installed), "0.7.0")

    def interrupted_merge(self, before_it_stops):
        """git does not come back from the installation; what it left on the disk decides the answer."""
        self.publish("0.7.1", ["n"])

        def run(arguments, **options):
            if "merge" in arguments:
                before_it_stops(arguments, options)
                raise subprocess.TimeoutExpired(arguments, 90)
            return subprocess.run(arguments, **options)

        return self.check(run=run)

    def test_an_installation_that_never_answered_but_is_done_is_installed(self):
        outcome = self.interrupted_merge(lambda arguments, options: subprocess.run(arguments, **options))
        self.assertEqual((outcome["kind"], outcome["after"]), (app_update.INSTALLED, "0.7.1"))
        self.assertEqual(app_update.file_version(self.installed), "0.7.1")

    def test_an_installation_that_never_started_changed_nothing(self):
        head = self.head()
        self.assertNothingChanged(self.interrupted_merge(lambda _arguments, _options: None), head)

    def test_an_installation_stopped_in_the_middle_never_says_nothing_changed(self):
        def half(_arguments, _options):
            self.write(self.installed, "engine.py", "half written")
            (self.installed / ".git/index.lock").write_text("")

        outcome = self.interrupted_merge(half)
        self.assertEqual(outcome["kind"], app_update.IMPOSSIBLE)
        self.assertNotIn("Nothing was changed", outcome["body"])
        self.assertIn("To go back to the previous state", outcome["body"])
        self.assertIn(str(self.installed / ".git/index.lock"), outcome["body"])

    def test_an_update_whose_files_cannot_be_counted_is_still_installed(self):
        self.publish("0.7.1", ["n"])

        def run(arguments, **options):
            if "diff" in arguments:
                raise subprocess.TimeoutExpired(arguments, 20)
            return subprocess.run(arguments, **options)

        outcome = self.check(run=run)
        self.assertEqual(outcome["kind"], app_update.INSTALLED)
        self.assertNotIn("file)", outcome["body"])

    def test_git_never_waits_for_a_password(self):
        seen = []

        def record(arguments, **options):
            seen.append(options)
            return subprocess.run(arguments, **options)

        self.check(run=record)
        self.assertTrue(all(o["env"]["GIT_TERMINAL_PROMPT"] == "0" and o["timeout"] and
                            o["stdin"] == subprocess.DEVNULL for o in seen))


class HelperTests(unittest.TestCase):
    def test_remote_host(self):
        self.assertEqual(app_update.remote_host("https://github.com/a/b.git"), "github.com")
        self.assertEqual(app_update.remote_host("https://user@github.com:443/a/b"), "github.com")
        self.assertEqual(app_update.remote_host("git@github.com:a/b.git"), "github.com")
        self.assertEqual(app_update.remote_host("ssh://git@github.com/a/b.git"), "github.com")
        self.assertEqual(app_update.remote_host("/srv/depot.git"), "")
        self.assertEqual(app_update.remote_host("file:///srv/depot.git"), "")

    def test_file_version_and_notes(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(app_update.file_version(folder))
            Path(folder, "CHANGELOG.md").write_text(
                "## Version 1.1.0 — d\n\n- a\n- b\n\n## Version 1.0.0 — d\n\n- c\n", encoding="utf-8")
            self.assertEqual(app_update.release_notes(folder, "1.1.0"), ["a", "b"])
            self.assertEqual(app_update.release_notes(folder, "1.0.0"), ["c"])
            self.assertEqual(app_update.release_notes(folder, "1.1"), [])


if __name__ == "__main__":
    unittest.main()
