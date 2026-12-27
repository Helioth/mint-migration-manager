"""Creation that is interrupted, cancelled or meets an odd file, and the launcher on the new computer."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

import engine
import privileged_archive
import restore_package_tools
from inventory_store import InventoryStore

ROOT = Path(__file__).resolve().parents[1]


class Folder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source, self.out, self.stage = self.root / "home", self.root / "out", self.root / "stage"
        for folder in (self.source, self.out, self.stage / "migration"):
            folder.mkdir(parents=True)

    def create(self):
        for name in ("manifest.json", "data-roots.json", "restore.sh"):
            (self.stage / "migration" / name).write_text("{}")
        archive = self.out / "a.tar.zst"
        result = privileged_archive.create_archive(
            self.stage, [str(self.source)], archive, self.out / "COPY_WARNINGS.json")
        return archive, result, json.loads((self.out / "COPY_WARNINGS.json").read_text())

    def preflight(self, archive):
        return subprocess.run(["/usr/bin/python3", "-I", "-B", str(ROOT / "restore_preflight.py"), str(archive),
                               "zstd"], capture_output=True, text=True, check=False)


class OddFileTests(Folder):
    def test_outgoing_relative_links_are_accepted_on_the_new_computer(self):
        """The shipped check used to refuse the whole package."""
        (self.source / "outlink").symlink_to("../" * 20 + "etc/hostname")
        (self.source / "rootlink").symlink_to("../" * (len(self.source.parts) - 1))
        (self.source / "inside").symlink_to("outlink")
        archive, _result, warnings = self.create()
        checked = self.preflight(archive)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(sorted(Path(item["path"]).name for item in warnings if item["kind"] == "link"),
                         ["outlink", "rootlink"])

    def test_sparse_file_with_two_names_is_a_valid_archive(self):
        disk = self.source / "disk.img"
        with open(disk, "wb") as output:
            output.truncate(40 * 1024 * 1024)
            output.seek(20 * 1024 * 1024)
            output.write(b"data" * 1000)
        os.link(disk, self.source / "same.img")
        archive, _result, _warnings = self.create()
        self.assertEqual(self.preflight(archive).returncode, 0)
        target = self.root / "extracted"
        target.mkdir()
        done = subprocess.run(["tar", "--zstd", "-xf", str(archive), "-C", str(target)], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        copy = target / str(self.source).lstrip("/")
        self.assertEqual((copy / "disk.img").read_bytes(), disk.read_bytes())
        self.assertEqual((copy / "disk.img").stat().st_ino, (copy / "same.img").stat().st_ino)

    def test_remarks_are_counted_by_kind(self):
        counts = engine.count_warnings([{"kind": "link"}, {"kind": "special"}, {"kind": "link"}, {"error": "x"}])
        self.assertEqual(counts, {"special": 1, "link": 2, "other": 1})
        self.assertFalse([text for kind, text in engine.WARNING_KINDS.items()
                          if kind != "absent" and "cannot be read" in text])

    def test_full_destination_is_named(self):
        text = privileged_archive._explain_output_error("zstd: error 70 : Write error : No space left on device", "/x")
        self.assertIn("Destination full", text)
        self.assertNotIn("Broken pipe", text)
        self.assertEqual(privileged_archive._explain_output_error("something else", self.out), "")


CHILD = """
import os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import privileged_archive
privileged_archive.os.geteuid = lambda: 0
def slow(*_a, **_k):
    late = sys.argv[2:] == ["late"]
    def stop(signum, _frame):
        nonlocal late
        if late:  # signal received just before the blocking call: it does not interrupt it
            late = False
            return
        privileged_archive._ABORT_SIGNALS.append(signum)
        raise InterruptedError("signal")
    signal.signal(signal.SIGTERM, stop)
    privileged_archive._archive_running = True
    privileged_archive._emit("WORKING|")
    if sys.argv[2:] == ["late"]:
        time.sleep(30)  # one blocking call, that only a signal interrupts
    else:  # like the real archive loop: short steps, each one checking for a stop request
        for _ in range(3000):
            privileged_archive._raise_if_signalled()
            time.sleep(0.01)
privileged_archive.create_archive = slow
sys.exit(privileged_archive.run_session())
"""


class LostWindowTests(Folder):
    """The helper keeps the promise even when the window is gone."""

    def setUp(self):
        super().setUp()
        self.log = self.root / "docker.log"
        program = self.root / "bin/docker"
        program.parent.mkdir()
        program.write_text(f'#!/bin/sh\necho "$*" >> "{self.log}"\n')
        program.chmod(0o755)
        self.package = self.root / "Mint-Migration-20261221-101010"
        self.package.mkdir()
        (self.package / "archive.partial").write_bytes(b"x" * 100)
        self.precious = self.root / "Documents"
        self.precious.mkdir()
        late = ["late"] if "late" in self._testMethodName else []
        self.session = subprocess.Popen(
            [sys.executable, "-B", "-c", CHILD, str(ROOT), *late], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env={"PATH": f"{program.parent}:/usr/bin:/bin", "HOME": str(self.source)})
        self.addCleanup(self.close)
        self.assertEqual(self.session.stdout.readline(), "READY\n")
        self.send({"guard": {"owner_uid": 0, "owner_gid": 0, "containers": ["web", "--rm"],
                             "folders": [str(self.package), str(self.precious), "../x"]}})

    def close(self):
        self.session.kill()
        self.session.wait()
        self.session.stdin.close()
        self.session.stdout.close()

    def send(self, request):
        self.session.stdin.write((request if isinstance(request, str) else json.dumps(request)) + "\n")
        self.session.stdin.flush()

    def start_archive(self):
        self.send({"stage": "/s", "roots": [], "archive": "/a", "warnings": "/w", "owner_uid": 0, "owner_gid": 0,
                   "compression": "standard", "guarded": True})
        self.assertEqual(self.session.stdout.readline(), "WORKING|\n")

    def assertUndone(self):
        self.session.wait(timeout=10)
        self.assertFalse(self.package.exists())
        self.assertTrue(self.precious.exists())  # only the folders of MMM can be deleted
        self.assertEqual(self.log.read_text(), "start web\n")

    def test_window_killed_before_the_archive(self):
        self.session.stdin.close()
        self.assertUndone()

    def test_window_killed_during_the_archive(self):
        self.start_archive()
        self.session.stdin.close()
        self.assertUndone()

    def test_a_signal_too_late_to_interrupt_is_sent_again(self):
        self.start_archive()
        self.session.stdin.close()
        self.assertUndone()

    def test_cancel_button_during_the_archive(self):
        self.start_archive()
        started = time.monotonic()
        self.send("CANCEL")
        self.assertEqual(self.session.stdout.readline(), "CANCELLED|\n")
        self.assertUndone()
        self.assertLess(time.monotonic() - started, 5)

    def test_orderly_end_keeps_the_package(self):
        self.send("DONE")
        self.session.wait(timeout=10)
        self.assertTrue(self.package.exists())
        self.assertFalse(self.log.exists())


class ControlTests(Folder):
    def test_cancelling_stops_a_running_command(self):
        control = engine.BackupControl()
        threading.Timer(0.2, control.cancel).start()
        started = time.monotonic()
        with self.assertRaises(engine.BackupCancelled):
            control.run(["sleep", "30"])
        self.assertLess(time.monotonic() - started, 5)
        with self.assertRaises(engine.BackupCancelled):
            control.check()

    def test_verification_accepts_a_good_archive_and_refuses_a_damaged_one(self):
        """No time limit any more; the check is the one of the new computer."""
        (self.source / "a").write_bytes(os.urandom(300_000))
        archive, _result, _warnings = self.create()
        steps = []
        digest = engine.verify_archive(archive, "zstd", callback=lambda text, _fraction: steps.append(text))
        self.assertEqual(digest, hashlib.sha256(archive.read_bytes()).hexdigest())
        self.assertTrue(any("Checking the archive" in text for text in steps))
        data = bytearray(archive.read_bytes())
        archive.write_bytes(data[:len(data) // 2])
        with self.assertRaisesRegex(RuntimeError, "Archive unreadable"):
            engine.verify_archive(archive, "zstd")

    def test_preparation_folder_has_room_or_nothing_starts(self):
        usage = namedtuple("usage", "total used free")
        free = {tempfile.gettempdir(): 10 ** 9, "/var/tmp": 10 ** 12}
        with mock.patch.object(engine.shutil, "disk_usage", side_effect=lambda path: usage(0, 0, free[str(path)])), \
                mock.patch.object(engine.tempfile, "mkdtemp", side_effect=lambda prefix, dir: f"{dir}/{prefix}x"):
            self.assertEqual(engine.choose_stage_folder(10 ** 8).parent, Path(tempfile.gettempdir()))
            self.assertEqual(engine.choose_stage_folder(10 ** 11).parent, Path("/var/tmp"))
            with self.assertRaisesRegex(RuntimeError, "No container was stopped"):
                engine.choose_stage_folder(10 ** 13)

    def test_only_the_newest_set_aside_inventory_is_kept(self):
        """The old ones held megabytes each."""
        database = self.root / "state/inventory.sqlite3"
        database.parent.mkdir()
        for stamp in ("20260101", "20260202"):
            (database.parent / f"inventory.sqlite3.invalid-{stamp}").write_text("old")
        database.write_text("this is not a database")
        self.assertIsNone(InventoryStore(database).load())
        kept = [path.read_text() for path in database.parent.glob("inventory.sqlite3.invalid-*")]
        self.assertEqual(kept, ["this is not a database"])


class LauncherTests(Folder):
    """RESTORE-CHATGPT.sh on a computer that lacks something."""

    def package(self):
        package = self.root / "package"
        info = package / "RESTORE-INFO"
        info.mkdir(parents=True)
        archive = package / "mint-migration.tar.zst"
        archive.write_bytes(b"archive")
        (package / "RESTORE.sh").write_text("x")
        for name in ("manifest-summary.json", "COPY_WARNINGS.json", "NOT-INCLUDED.md", "RESTORE-GUIDE.md",
                     "CHATGPT-RESTORE-PROMPT.md", "README.txt", "RESTORE-PREFLIGHT.py", "RESTORE-CATALOG.json",
                     "RESTORE-CATALOG.md", "SOFTWARE-CATALOG.md", "DESKTOP-COMMANDER-SETUP.md",
                     "DESKTOP-COMMANDER-SETUP-PROMPT.md", "SHA256SUMS.txt"):
            (info / name).write_text("{}")
        script = info / "RESTORE-CHATGPT.sh"
        script.write_text(restore_package_tools.chatgpt_script("mint-migration.tar.zst", "20261221-101010"))
        return script, archive

    def test_missing_tool_gives_the_command_to_type(self):
        """C1; curl is only needed later, by the agent, and must not stop the extraction."""
        script, _archive = self.package()
        tools = self.root / "tools"
        tools.mkdir()
        for path in Path("/usr/bin").iterdir():
            if path.name not in ("zstd", "curl"):
                (tools / path.name).symlink_to(path)
        done = subprocess.run(["/usr/bin/bash", str(script)], capture_output=True, text=True, input="",
                              env={"PATH": str(tools), "HOME": str(self.source)}, timeout=30)
        self.assertEqual(done.returncode, 2)
        self.assertIn("sudo apt update && sudo apt install zstd\n", done.stderr)
        self.assertNotIn("curl", done.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_archive_explains_how_to_read_it(self):
        """Another account number on a Linux-formatted disk."""
        script, archive = self.package()
        archive.chmod(0)
        done = subprocess.run(["/usr/bin/bash", str(script)], capture_output=True, text=True, input="",
                              env={"PATH": "/usr/bin:/bin", "HOME": str(self.source)}, timeout=30)
        self.assertEqual(done.returncode, 2)
        self.assertIn("sudo chown", done.stderr)
        self.assertIn("sudo cp -r", done.stderr)  # as a fallback, if the medium refuses chown

    def test_the_mount_decides_between_chown_and_a_copy(self):
        """A read-only medium gets a copy; a folder this account cannot write on a writable disk
        (another account on the same Linux disk) still gets chown. Both launchers, whatever the folder mode."""
        script, archive = self.package()
        package = archive.parent
        (package / "RESTORE.sh").write_text(restore_package_tools.menu_script())
        archive.chmod(0)
        package.chmod(0o555)
        self.addCleanup(package.chmod, 0o755)
        copy = f"sudo cp -r {package} ~/ && sudo chown -R {os.getuid()}:{os.getgid()} ~/package"
        chown = f"sudo chown {os.getuid()}:{os.getgid()} {archive}"

        def tools(findmnt_options):
            folder = self.root / f"tools-{findmnt_options or 'none'}"
            if not folder.exists():
                folder.mkdir()
                for path in Path("/usr/bin").iterdir():
                    if path.name != "findmnt":
                        (folder / path.name).symlink_to(path)
                if findmnt_options:
                    fake = folder / "findmnt"
                    fake.write_text(f"#!/bin/sh\necho {findmnt_options}\n")
                    fake.chmod(0o755)
            return str(folder)

        for options, read_only in (("ro,nosuid,nodev,relatime", True), ("rw,nosuid,nodev,relatime", False),
                                   (None, False)):  # no findmnt: the file system itself is asked (writable here)
            # RESTORE-CHATGPT.sh asks for findmnt before anything else; RESTORE.sh does without it.
            for launcher in (script, package / "RESTORE.sh") if options else (package / "RESTORE.sh",):
                with self.subTest(options=options, launcher=launcher.name):
                    done = subprocess.run(["/usr/bin/bash", str(launcher)], capture_output=True, text=True, input="",
                                          env={"PATH": tools(options), "HOME": str(self.source)}, timeout=30)
                    text = done.stdout + done.stderr
                    self.assertEqual(done.returncode, 2, text)
                    self.assertIn(copy, text)
                    if read_only:
                        self.assertIn("read-only", text)
                        self.assertNotIn(f"sudo chown {os.getuid()}", text)
                    else:
                        self.assertNotIn("read-only", text)
                        self.assertIn(chown, text)

    def test_extraction_does_not_print_harmless_header_messages(self):
        text = restore_package_tools.chatgpt_script("mint-migration.tar.zst", "20261221-101010")
        self.assertIn("--warning=no-unknown-keyword", text)


if __name__ == "__main__":
    unittest.main()
