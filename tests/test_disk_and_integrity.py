"""What was written is really on the disk, whole, and is recognised as such on the new computer."""
import errno
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import apt_profile
import engine
import exclusion_policy
import package_factory as factory
import privileged_archive
import restore_package_tools
import software_discovery
from inventory_store import InventoryStore


class Folder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mmm-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source, self.out, self.stage = self.root / "home", self.root / "out", self.root / "stage"
        for folder in (self.source, self.out, self.stage / "migration"):
            folder.mkdir(parents=True)
        for name in ("manifest.json", "data-roots.json", "restore.sh"):
            (self.stage / "migration" / name).write_text("{}")
        (self.source / "letter.txt").write_text("hello")

    def archive(self, *roots):
        archive = self.out / "a.tar.zst"
        with redirect_stdout(io.StringIO()):
            result = privileged_archive.create_archive(
                self.stage, [str(root) for root in roots or [self.source]], archive, self.out / "COPY_WARNINGS.json")
        return archive, result, json.loads((self.out / "COPY_WARNINGS.json").read_text())


class WrittenToDiskTests(Folder):
    def test_a_disk_that_fails_at_the_last_moment_is_an_error(self):
        """Without fsync, a full or failing disk was only noticed after “Package created”."""
        with mock.patch.object(privileged_archive.os, "fsync", side_effect=OSError(errno.EIO, "Input/output error")), \
                self.assertRaisesRegex(RuntimeError, "could not save the archive"):
            self.archive()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_full_disk_at_the_last_moment_is_named(self):
        with mock.patch.object(privileged_archive.os, "fsync",
                               side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                self.assertRaisesRegex(RuntimeError, "(?i)full|space"):
            self.archive()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_share_that_cannot_confirm_is_accepted(self):
        with mock.patch.object(privileged_archive.os, "fsync", side_effect=OSError(errno.EINVAL, "Invalid")):
            self.assertTrue(self.archive()[0].is_file())

    def test_the_package_files_too_are_written_out(self):
        (self.out / "sub").mkdir()
        (self.out / "sub/file").write_text("x")
        flushed = []
        with mock.patch.object(engine.privileged_archive, "flush_to_disk",
                               side_effect=lambda fd: flushed.append(os.readlink(f"/proc/self/fd/{fd}"))):
            engine.flush_package(self.out)
        self.assertEqual(flushed, [str(self.out / "sub"), str(self.out / "sub/file"), str(self.out), str(self.root)])
        with mock.patch.object(engine.privileged_archive, "flush_to_disk", side_effect=OSError(errno.EIO, "I/O")), \
                self.assertRaisesRegex(RuntimeError, "could not save"):
            engine.flush_package(self.out)

    def test_the_check_reads_the_disk_again(self):
        archive = self.archive()[0]
        asked = []
        with mock.patch.object(engine.os, "posix_fadvise", side_effect=lambda *arguments: asked.append(arguments[3])):
            engine.verify_archive(archive, "zstd")
        self.assertEqual(asked, [os.POSIX_FADV_DONTNEED])

    def test_nobody_else_can_read_the_archive(self):
        with redirect_stdout(io.StringIO()):
            archive = self.out / "b.tar.zst"
            privileged_archive.create_archive(self.stage, [str(self.source)], archive, self.out / "w.json",
                                              os.getuid(), os.getgid())
        self.assertEqual((archive.stat().st_mode & 0o777, (self.out / "w.json").stat().st_mode & 0o777),
                         (0o600, 0o600))

    def test_not_enough_room_is_refused_before_the_copy(self):
        usage = namedtuple("usage", "total used free")
        (self.source / "film.mkv").write_bytes(os.urandom(200_000))
        with mock.patch.object(engine.shutil, "disk_usage", return_value=usage(10 ** 6, 10 ** 6, 10 ** 5)), \
                mock.patch.object(engine, "create_archive_as_root", side_effect=AssertionError("copy started")), \
                self.assertRaisesRegex(RuntimeError, "(?i)space"):
            factory.create([self.source], self.out)
        self.assertEqual(list(self.out.iterdir()), [])


class OddSourceTests(Folder):
    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_root_that_cannot_be_reached_is_named_and_the_rest_is_copied(self):
        closed = self.root / "vault"
        (closed / "clair").mkdir(parents=True)
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o755)
        archive, _result, warnings = self.archive(closed / "clair", self.root / "absent", self.source)
        self.assertEqual([(item["path"], item["cause"]) for item in warnings],
                         [(str(closed / "clair"), "denied"), (str(self.root / "absent"), "vanished")])
        self.assertIn("letter.txt", subprocess.run(["tar", "--zstd", "-tf", archive], capture_output=True,
                                                   text=True, check=True).stdout)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_file_that_refuses_to_be_read_is_named(self):
        (self.source / "secret").write_text("x")
        (self.source / "secret").chmod(0)
        warnings = self.archive()[2]
        self.assertEqual([(item["path"], item["kind"], item["cause"]) for item in warnings],
                         [(str(self.source / "secret"), "absent", "denied")])

    def test_a_pipe_that_takes_the_name_of_a_file_does_not_block_the_copy(self):
        """The name was a file when it was looked at, and a pipe when it was opened."""
        victim = self.source / "letter.txt"
        real_open = os.open

        def swap(path, flags, *rest, **options):
            if str(path) == str(victim) and not flags & os.O_DIRECTORY:
                victim.unlink()
                os.mkfifo(victim)
            return real_open(path, flags, *rest, **options)

        outcome = []
        with mock.patch.object(privileged_archive.os, "open", side_effect=swap):
            worker = threading.Thread(target=lambda: outcome.append(self.archive_member(victim)), daemon=True)
            worker.start()
            worker.join(10)
        self.assertFalse(worker.is_alive(), "the copy waits for a pipe for ever")
        self.assertEqual(outcome, [["absent"]])

    def archive_member(self, path):
        warnings = []
        with tarfile.open(fileobj=io.BytesIO(), mode="w") as stream:
            privileged_archive.add_tree(stream, path, "home/letter.txt", warnings, {"files": 0})
        return [item["kind"] for item in warnings]

    def test_a_link_is_copied_as_a_link_never_followed(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        (outside / "private.txt").write_text("outside the selection")
        (self.source / "lien").symlink_to(outside)
        archive = self.archive()[0]
        listing = subprocess.run(["tar", "--zstd", "-tvf", archive], capture_output=True, text=True, check=True).stdout
        self.assertIn("lien -> ", listing)
        self.assertNotIn("private.txt", listing)

    def test_an_encrypted_folder_is_not_called_a_network_share(self):
        self.assertEqual(exclusion_policy.separate_mount_label("fuse.sshfs")[0], "network share")
        self.assertEqual(exclusion_policy.separate_mount_label("nfs4")[0], "network share")
        name, where = exclusion_policy.separate_mount_label("fuse.gocryptfs")
        self.assertEqual(name, "encrypted folder open here")
        self.assertIn("password", where)

    def test_a_password_that_contains_an_at_sign_is_hidden_whole(self):
        for address in ("https://me:p@ss@repo.example/ubuntu", "https://me:pass@repo.example/ubuntu"):
            self.assertEqual(apt_profile.mask_credentials(f"deb {address} noble main"),
                             "deb https://***@repo.example/ubuntu noble main")
        self.assertEqual(apt_profile.mask_credentials("deb https://repo.example/a@b noble"),
                         "deb https://repo.example/a@b noble")


class StoredAnalysisTests(Folder):
    def test_a_file_number_of_64_bits_is_stored(self):
        """Some file systems (exFAT, shares) use the whole range; SQLite refused it and lost the analysis."""
        identity = (2 ** 63 + 5, 2 ** 64 - 1)
        path = str(self.source / "letter.txt")
        inventory = {**factory.inventory([], factory.report()),
                     "entries": [(path, identity, 7, frozenset({"personal_data"}))], "inode_sizes": {identity: 7},
                     "fingerprints": {path: (*identity, 7, 1, 1)}}
        store = InventoryStore(self.root / "state/inventory.sqlite3")
        store.save(factory.report(), inventory)
        loaded = store.load()["inventory"]
        self.assertEqual(loaded["entries"], [(path, identity, 7, frozenset({"personal_data"}))])
        self.assertEqual(loaded["fingerprints"][path][:2], identity)

    def test_an_analysis_another_window_is_writing_is_not_thrown_away(self):
        database = self.root / "state/inventory.sqlite3"
        store = InventoryStore(database)
        store.save(factory.report(), factory.inventory([self.source], factory.report()))
        other = sqlite3.connect(database)
        self.addCleanup(other.close)
        other.execute("PRAGMA journal_mode=DELETE")
        other.execute("BEGIN EXCLUSIVE")
        real_connect = sqlite3.connect
        with mock.patch.object(sqlite3, "connect",
                               side_effect=lambda *arguments, **options: real_connect(
                                   *arguments, **{**options, "timeout": 0.05})):
            self.assertIsNone(store.load())
        other.rollback()
        self.assertEqual([item.name for item in database.parent.glob("*invalid*")], [])
        self.assertIsNotNone(store.load())


class NewComputerTests(Folder):
    """The launchers of a real package, on a copy that is damaged in some way."""

    def setUp(self):
        super().setUp()
        self.package = Path(factory.create([self.source], self.out)["directory"])
        self.info = self.package / "RESTORE-INFO"
        self.sums = self.info / "SHA256SUMS.txt"
        self.new_home = self.root / "new"
        self.new_home.mkdir()
        # Nothing may open a window or a terminal here.
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name in ("zenity", "xdg-open", "gnome-terminal", "x-terminal-emulator", "wl-copy", "xclip"):
            (self.tools / name).write_text("#!/bin/sh\nexit 1\n")
            (self.tools / name).chmod(0o755)

    def run_launcher(self, name="RESTORE.sh", answers="7\n"):
        path = self.package / name if name == "RESTORE.sh" else self.info / name
        done = subprocess.run(["bash", str(path)], input=answers, text=True, capture_output=True, timeout=60,
                              env={"PATH": f"{self.tools}:/usr/bin:/bin", "HOME": str(self.new_home), "LANG": "C.UTF-8"})
        return done.returncode, done.stdout + done.stderr

    def assertRefused(self, *words, code=3):
        for launcher in ("RESTORE.sh", "RESTORE-CHATGPT.sh"):
            with self.subTest(launcher=launcher):
                found, text = self.run_launcher(launcher, str(self.new_home) + "\n\n")
                self.assertEqual(found, code, text)
                for word in words:
                    self.assertIn(word, text)
        self.assertEqual(list(self.new_home.iterdir()), [], "something was extracted")

    def test_a_sound_package_is_accepted(self):
        code, text = self.run_launcher()
        self.assertEqual(code, 0, text)
        self.assertNotIn("damaged", text)

    def test_a_damaged_archive_is_refused(self):
        archive = next(self.package.glob("*.tar.zst"))
        data = bytearray(archive.read_bytes())
        data[len(data) // 2] ^= 0xFF
        archive.write_bytes(data)
        self.assertRefused("SHA-256")

    def test_a_shortened_archive_is_refused(self):
        archive = next(self.package.glob("*.tar.zst"))
        archive.write_bytes(archive.read_bytes()[:-20])
        self.assertRefused("SHA-256")

    def test_a_list_of_sums_cut_at_the_end_of_a_line_is_refused(self):
        """An interrupted copy: every line that is left is right, and the archive is no longer in it."""
        lines = self.sums.read_text().splitlines(keepends=True)
        self.assertIn(".tar.zst", lines[-1])
        self.sums.write_text("".join(lines[:-1]))
        self.assertRefused("it lacks: ../mint-migration.tar.zst")

    def test_an_archive_that_is_not_the_described_one_is_refused(self):
        """The archive of another package, with its sums made again: the description no longer matches."""
        archive = next(self.package.glob("*.tar.zst"))
        old = hashlib.sha256(archive.read_bytes()).hexdigest()
        (self.source / "letter.txt").write_text("other content")
        archive.write_bytes(self.archive()[0].read_bytes())
        new = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.sums.write_text(self.sums.read_text().replace(old, new))
        self.assertRefused("manifest-summary.json")

    def test_a_missing_file_is_refused(self):
        (self.info / "COPY_WARNINGS.json").unlink()
        self.assertRefused("COPY_WARNINGS.json", code=2)

    def test_too_little_room_gives_the_figures_and_extracts_nothing(self):
        script = self.info / "RESTORE-CHATGPT.sh"
        text = script.read_text()
        measured = "available = int(st.f_bavail) * int(st.f_frsize)"
        self.assertEqual(text.count(measured), 1)
        script.write_text(text.replace(measured, "available = 1000"))
        self.sums.write_text(restore_package_tools.package_checksums(
            self.package, "mint-migration.tar.zst",
            hashlib.sha256(next(self.package.glob("*.tar.zst")).read_bytes()).hexdigest()))
        _code, shown = self.run_launcher("RESTORE-CHATGPT.sh", str(self.new_home) + "\n")
        self.assertIn("Not enough free space", shown)
        self.assertIn("1000 available", shown)
        self.assertEqual(list(self.new_home.iterdir()), [])

    def test_an_unfinished_package_is_not_made_to_look_sound(self):
        summary = json.loads((self.info / "manifest-summary.json").read_text())
        for name in ("INCOMPLETE.txt", "manifest-summary.json"):
            with self.subTest(sign=name), tempfile.TemporaryDirectory(dir=self.root) as folder:
                old = Path(folder)
                (old / "mint-migration.tar.zst").write_bytes(b"debut")
                (old / "manifest-summary.json").write_text(json.dumps(
                    {**summary, "verified": name == "INCOMPLETE.txt"}))
                if name == "INCOMPLETE.txt":
                    (old / name).write_text("stopped")
                before = sorted(item.name for item in old.iterdir())
                with self.assertRaisesRegex(ValueError, "marked as incomplete"):
                    restore_package_tools.retrofit_existing_package(old, "20261225-100000")
                self.assertEqual(sorted(item.name for item in old.iterdir()), before)

    def test_a_refused_conversion_leaves_the_package_as_it_was(self):
        """“package unchanged” was said after a file had been moved."""
        old = self.root / "old"
        old.mkdir()
        (old / "mint-migration.tar.zst").write_bytes(b"other content")
        (old / "manifest-summary.json").write_text(json.dumps({"sha256": "0" * 64}))
        with self.assertRaisesRegex(ValueError, "package unchanged"):
            restore_package_tools.retrofit_existing_package(old, "20261225-100000")
        self.assertEqual(sorted(item.name for item in old.iterdir()), ["manifest-summary.json", "mint-migration.tar.zst"])


class ScoutHistoryTests(Folder):
    """Update Scout evolves on its own: its history is read, never trusted blindly nor changed."""

    def database(self, rows, name="history.sqlite3", wal=False):
        path = self.root / name
        with sqlite3.connect(path) as db:
            if wal:
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE version_history(item_id TEXT NOT NULL,kind TEXT NOT NULL,version TEXT NOT NULL,
                first_seen_at REAL NOT NULL,last_seen_at REAL NOT NULL,source_date TEXT,source TEXT NOT NULL DEFAULT '')""")
            db.executemany("INSERT INTO version_history VALUES(?,?,?,?,?,'','x')", rows)
        db.close()
        return path

    @staticmethod
    def attach(path, *items):
        items = [{"name": "", "installer_kind": "", **item} for item in items]
        return software_discovery._attach_update_scout(items, path), items

    def test_a_version_already_installed_is_not_offered(self):
        """Scout keeps the old “available” row once the update is done."""
        now = time.time()
        path = self.database([
            ("flatpak:system:a.b.C", "installed", "1.0", now - 9e5, now - 8e5),
            ("flatpak:system:a.b.C", "available", "2.0", now - 9e5, now - 8e5),
            ("flatpak:system:a.b.C", "installed", "2.0", now - 100, now),
            ("flatpak:system:d.e.F", "installed", "3.0", now - 100, now),
            ("flatpak:system:d.e.F", "available", "4.0", now - 100, now)])
        _scout, (done, waiting) = self.attach(path, {"name": "a.b.C", "installer_kind": "flatpak"},
                                              {"name": "d.e.F", "installer_kind": "flatpak"})
        self.assertEqual([(item["update_scout"]["installed_version"], item["update_scout"]["available_version"])
                          for item in (done, waiting)], [("2.0", ""), ("3.0", "4.0")])
        self.assertTrue(done["update_scout"]["fresh"])  # the last check counts, not the one before it

    def test_programs_scout_follows_and_the_catalogue_ignores_are_named(self):
        now = time.time()
        path = self.database([("new:type:x", "installed", "1", now, now),
                              ("vanished:y", "installed", "1", now - 9e6, now - 8e6)])
        scout, _items = self.attach(path, {"name": "z", "installer_kind": "apt"})
        self.assertEqual(scout["unknown_to_catalog"], ["new:type:x"])
        self.assertEqual(scout["unmatched_item_ids"], ["new:type:x", "vanished:y"])

    def program(self, path, text, mode=0o755):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text)
        path.chmod(mode)
        return path

    def test_programs_installed_by_hand_for_the_account_are_listed(self):
        """gh and Claude Code have no launcher in the menu: the list of software to reinstall lacked them."""
        binary = self.program(self.source / ".local/bin/gh", b"\x7fELF")
        version = self.program(self.source / ".local/share/claude/versions/2.1.337", b"\x7fELF")
        (self.source / ".local/bin/claude").symlink_to(version)
        with mock.patch.object(software_discovery, "_run", return_value=(
                "gh version 2.108.0 (2026-12-16)\nhttps://github.com/cli/cli/releases/tag/v2.108.0")) as run:
            items = software_discovery._account_programs(self.source)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], [str(binary)])
        self.assertEqual([(item["name"], item["current_version"], item["local_copy_required"]) for item in items],
                         [("GitHub CLI", "2.108.0", False), ("Claude Code", "2.1.337", False)])
        now = time.time()
        path = self.database([("gh", "installed", "2.108.0", now, now),
                              ("auto:claude", "installed", "2.1.337", now, now)])
        scout = software_discovery._attach_update_scout(items, path)
        self.assertEqual((scout["matched_items"], scout["unknown_to_catalog"]), (2, []))

    def test_a_file_with_the_same_name_is_not_taken_for_the_program(self):
        self.program(self.source / ".local/bin/gh", b"\x7fELF")
        self.program(self.source / ".local/bin/claude", b"#!/bin/sh\n")
        with mock.patch.object(software_discovery, "_run", return_value="gh version 1.0 other program"):
            self.assertEqual(software_discovery._account_programs(self.source), [])
        self.program(self.source / ".local/bin/gh", b"#!/bin/sh\n")
        with mock.patch.object(software_discovery, "_run", side_effect=AssertionError("script started")):
            self.assertEqual(software_discovery._account_programs(self.source), [])

    def test_a_product_a_container_and_the_firmware_are_recognised(self):
        now = time.time()
        game = self.source / "games/doom"
        engine_file = self.program(game / "Engine-5.0.4.AppImage", b"\x7fELF")
        script = self.program(game / "start.sh", f'#!/bin/bash\n"{engine_file}" doom.wad  # Absent.AppImage\n'.encode())
        path = self.database([(item_id, kind, version, now, now) for item_id, kind, version in (
            ("manual:usr-local:Wolfram/WolframEngine/14.3", "installed", "14.3"),
            ("manual:usr-local:Wolfram/WolframEngine/13.0", "installed", "13.0"),
            (f"uzdoom:{game}", "installed", "5.0.4"),
            ("docker:open-webui", "installed", "0.14.3"), ("docker:gone", "installed", "1"),
            ("lenovo-bios:20ZZ", "installed", "1.43"), ("lenovo-bios:20ZZ", "available", "1.44"),
            ("lenovo-bios:20YY", "installed", "1.00"))])
        items = [{"name": "WolframEngine", "installer_kind": "manual_system", "current_version": "14.3",
                  "target_path": "/usr/local/Wolfram/WolframEngine"},
                 {"name": "Doom", "installer_kind": "local", "target_path": str(script)}]
        (self.root / "product_name").write_text("20ZZ00TEST\n")
        with mock.patch.object(software_discovery, "PRODUCT_NAME", self.root / "product_name"):
            scout = software_discovery._attach_update_scout(items, path, ["open-webui\timage\tUp 3 days"])
        self.assertEqual([item["update_scout"]["installed_version"] for item in items], ["14.3", "5.0.4"])
        self.assertEqual([(item["item_id"], item["installed_version"], item["available_version"])
                          for item in scout["known_elsewhere"]],
                         [("docker:open-webui", "0.14.3", ""), ("lenovo-bios:20ZZ", "1.43", "1.44")])
        # The container that is gone, the other computer and the other version stay to be checked.
        self.assertEqual(scout["unknown_to_catalog"], ["docker:gone", "lenovo-bios:20YY",
                                                       "manual:usr-local:Wolfram/WolframEngine/13.0"])
        lines = software_discovery.scout_elsewhere_lines(scout)
        self.assertIn("BIOS of this computer (20ZZ), version 1.43 (available: 1.44)", lines[1])

    def test_reading_leaves_no_file_in_the_folder_of_scout(self):
        path = self.database([("gh", "installed", "2.0", 1, 1)], wal=True)
        before = {item.name: item.read_bytes() for item in self.root.iterdir() if item.is_file()}
        self.assertEqual(list(before), ["history.sqlite3"])
        self.assertTrue(software_discovery._read_update_scout_history(path)["available"])
        self.assertEqual({item.name: item.read_bytes() for item in self.root.iterdir() if item.is_file()}, before)

    def test_a_database_of_another_shape_is_said_not_guessed(self):
        path = self.root / "history.sqlite3"
        for text in ("CREATE TABLE version_history(item_id TEXT, value TEXT)", "CREATE TABLE other(x)"):
            path.unlink(missing_ok=True)
            with sqlite3.connect(path) as db:
                db.execute(text)
            db.close()
            found, items = self.attach(path, {"name": "gh", "installer_kind": "apt"})
            self.assertFalse(found["available"])
            self.assertNotIn("update_scout", items[0])
        path.write_text("not a database")
        self.assertFalse(self.attach(path)[0]["available"])

    def test_the_folders_of_scout_follow_its_own_rule(self):
        folders = software_discovery.update_scout_folders
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/elsewhere/state", "XDG_DATA_HOME": "relative"}):
            os.environ.pop("XDG_CONFIG_HOME", None)
            self.assertEqual(folders("/home/x"), {
                "data": Path("/home/x/.local/share/update-scout"),
                "state": Path("/elsewhere/state/update-scout"),
                "config": Path("/home/x/.config/update-scout")})

    def test_one_odd_launcher_does_not_stop_the_analysis(self):
        for line in ("~unknown-account/bin/x", "/" + "a" * 5000, "x\0y", '"not closed'):
            self.assertEqual(software_discovery._exec_target(line), "", line[:30])

    def test_a_flatpak_identifier_keeps_its_capitals(self):
        entry = {"Exec": "/usr/bin/flatpak run --branch=stable --arch=x86_64 org.gimp.GIMP @@u %U @@", "Name": "GIMP"}
        self.assertEqual(software_discovery._installer_kind(entry, "/usr/bin/flatpak")[:2], ("flatpak", "org.gimp.GIMP"))


if __name__ == "__main__":
    unittest.main()
