"""Fault injection for the privileged archiver: a member body that cannot be
streamed completely must abort and delete the whole archive, never become a
per-file warning that silently shifts the TAR stream."""
import io
import json
import os
import signal
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import privileged_archive


class ArchiveFaultInjectionTests(unittest.TestCase):
    def _layout(self, base: Path):
        stage = base / "stage"
        (stage / "migration").mkdir(parents=True)
        (stage / "migration" / "manifest.json").write_text("{}")
        source = base / "source"
        source.mkdir()
        (source / "before.txt").write_text("before")
        (source / "victim.bin").write_bytes(os.urandom(256 * 1024))
        (source / "zafter.txt").write_text("after")
        output = base / "out"
        output.mkdir()
        return stage, source, output / "archive.tar.zst", output / "COPY_WARNINGS.json"

    def _create(self, stage, source, archive, warnings):
        return privileged_archive.create_archive(
            stage, [source], archive, warnings, os.getuid(), os.getgid(), "standard")

    def _assert_no_output(self, archive: Path, warnings: Path):
        self.assertFalse(archive.exists(), "incomplete archive left on disk")
        self.assertFalse(warnings.exists(), "warnings file written for an aborted archive")

    def test_file_shrinking_while_read_is_padded_and_reported(self):
        with tempfile.TemporaryDirectory(prefix="mm-fault-short-read-") as temp:
            stage, source, archive, warnings = self._layout(Path(temp))
            original_filter = privileged_archive.metadata_filter

            def shrinking_filter(source_path, warning_list):
                apply = original_filter(source_path, warning_list)

                def wrapped(member):
                    result = apply(member)
                    if Path(source_path).name == "victim.bin":
                        # Size already captured in the header: the body read
                        # will now come up short (file truncated during backup).
                        os.truncate(source_path, 1000)
                    return result
                return wrapped

            with patch.object(privileged_archive, "metadata_filter", side_effect=shrinking_filter):
                result = self._create(stage, source, archive, warnings)
            self.assertEqual(result["incomplete"], 1)
            noted = [item for item in json.loads(warnings.read_text(encoding="utf-8"))
                     if item.get("kind") == "incomplete"]
            self.assertEqual([Path(item["path"]).name for item in noted], ["victim.bin"])
            # The archive stays readable: the missing bytes are zeros, and the
            # files after the short one are intact.
            listing = subprocess.run(["tar", "-tvf", str(archive)], capture_output=True, text=True)
            self.assertEqual(listing.returncode, 0, listing.stderr)
            plain = subprocess.run(["zstd", "-dc", str(archive)], capture_output=True, check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(plain)) as tf:
                member = next(item for item in tf if item.name.endswith("victim.bin"))
                content = tf.extractfile(member).read()
            self.assertEqual(len(content), member.size)
            self.assertEqual(content[1000:].strip(b"\0"), b"")

    def test_io_error_mid_body_is_never_a_warning(self):
        with tempfile.TemporaryDirectory(prefix="mm-fault-eio-") as temp:
            stage, source, archive, warnings = self._layout(Path(temp))
            original_copy = tarfile.copyfileobj

            def failing_copy(src, dst, length=None, exception=OSError, bufsize=None):
                if length and length >= 256 * 1024:
                    dst.write(src.read(4096))
                    raise OSError(5, "Input/output error")
                return original_copy(src, dst, length, exception, bufsize)

            with patch.object(tarfile, "copyfileobj", side_effect=failing_copy):
                with self.assertRaises(privileged_archive.ArchiveStreamAborted):
                    self._create(stage, source, archive, warnings)
            self._assert_no_output(archive, warnings)

    def test_interrupted_error_mid_body_propagates(self):
        with tempfile.TemporaryDirectory(prefix="mm-fault-eintr-") as temp:
            stage, source, archive, warnings = self._layout(Path(temp))
            original_copy = tarfile.copyfileobj

            def interrupted_copy(src, dst, length=None, exception=OSError, bufsize=None):
                if length and length >= 256 * 1024:
                    dst.write(src.read(4096))
                    raise InterruptedError("simulated EINTR")
                return original_copy(src, dst, length, exception, bufsize)

            with patch.object(tarfile, "copyfileobj", side_effect=interrupted_copy):
                with self.assertRaises(InterruptedError):
                    self._create(stage, source, archive, warnings)
            self._assert_no_output(archive, warnings)

    def _signal_during_body(self, signum, swallow: bool):
        with tempfile.TemporaryDirectory(prefix="mm-fault-signal-") as temp:
            stage, source, archive, warnings = self._layout(Path(temp))
            original_copy = tarfile.copyfileobj
            previous = signal.getsignal(signum)

            def signalled_copy(src, dst, length=None, exception=OSError, bufsize=None):
                if length and length >= 256 * 1024:
                    try:
                        os.kill(os.getpid(), signum)
                    except InterruptedError:
                        if not swallow:
                            raise
                        # A careless library swallowing the exception must
                        # not lose the termination request.
                return original_copy(src, dst, length, exception, bufsize)

            with patch.object(tarfile, "copyfileobj", side_effect=signalled_copy):
                with self.assertRaises(InterruptedError):
                    self._create(stage, source, archive, warnings)
            self._assert_no_output(archive, warnings)
            self.assertEqual(signal.getsignal(signum), previous, "signal handler not restored")

    def test_sigterm_during_member_body_aborts(self):
        self._signal_during_body(signal.SIGTERM, swallow=False)

    def test_sigint_during_member_body_aborts(self):
        self._signal_during_body(signal.SIGINT, swallow=False)

    def test_swallowed_signal_is_still_honoured(self):
        self._signal_during_body(signal.SIGTERM, swallow=True)

    def test_errors_before_member_output_remain_warnings(self):
        if os.geteuid() == 0:
            self.skipTest("root bypasses permission checks")
        with tempfile.TemporaryDirectory(prefix="mm-fault-preheader-") as temp:
            stage, source, archive, warnings = self._layout(Path(temp))
            locked_file = source / "locked.bin"
            locked_file.write_bytes(b"secret")
            locked_file.chmod(0)
            locked_dir = source / "locked-dir"
            locked_dir.mkdir()
            (locked_dir / "inner.txt").write_text("x")
            locked_dir.chmod(0)
            try:
                result = self._create(stage, source, archive, warnings)
            finally:
                locked_dir.chmod(0o700)
                locked_file.chmod(0o600)
            self.assertTrue(archive.is_file())
            self.assertGreaterEqual(result["warnings"], 1)
            reported = json.loads(warnings.read_text(encoding="utf-8"))
            self.assertTrue(any("locked" in item["path"] for item in reported))
            listing = subprocess.run(["tar", "-tf", str(archive)], capture_output=True,
                                     text=True, check=True, timeout=30).stdout
            # The stream stays aligned: members after the unreadable entries are intact.
            self.assertIn("zafter.txt", listing)
            self.assertIn("victim.bin", listing)


    def test_add_tree_keeps_mountpoint_directory_but_does_not_cross_device(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory(prefix="mm-mount-boundary-") as temp:
            root = Path(temp) / "source"
            (root / "mounted").mkdir(parents=True)
            (root / "mounted" / "secret.bin").write_bytes(b"must-not-be-archived")
            (root / "normal").mkdir()
            (root / "normal" / "safe.txt").write_text("safe")
            (root / "root.txt").write_text("root")
            mounted = root / "mounted"
            root_device = os.stat(root).st_dev
            actual_stat = os.stat
            added = []

            def fake_stat(path, *args, **kwargs):
                result = actual_stat(path, *args, **kwargs)
                if Path(path) == mounted and stat.S_ISDIR(result.st_mode):
                    return SimpleNamespace(
                        st_dev=root_device + 1,
                        st_ino=result.st_ino,
                        st_mode=result.st_mode,
                        st_size=result.st_size,
                        st_blocks=getattr(result, "st_blocks", 0),
                        st_nlink=result.st_nlink,
                    )
                return result

            def fake_add_path(_tf, source, archive_name, _warnings):
                added.append((Path(source), archive_name))
                return True

            warnings = []
            stats = {"items": 0, "files": 0, "bytes": 0}
            with patch.object(privileged_archive, "add_path", side_effect=fake_add_path), \
                 patch.object(privileged_archive.os, "stat", side_effect=fake_stat):
                privileged_archive.add_tree(object(), root, "source", warnings, stats)

            added_paths = {path for path, _name in added}
            self.assertIn(root, added_paths)
            self.assertIn(mounted, added_paths, "Mountpoint directory entry should be retained")
            self.assertIn(root / "normal", added_paths)
            self.assertIn(root / "normal" / "safe.txt", added_paths)
            self.assertIn(root / "root.txt", added_paths)
            self.assertNotIn(mounted / "secret.bin", added_paths)
            self.assertEqual(stats["files"], 2)
            self.assertTrue(any("another file system" in item["error"] for item in warnings))


if __name__ == "__main__":
    unittest.main()
