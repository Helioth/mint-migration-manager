import io
import json
import lzma
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import restore_preflight


class RestorePreflightTests(unittest.TestCase):
    def _write_tar(self, path: Path, entries: list[tuple[str, bytes | None, str | None]]) -> None:
        with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as archive:
            for name, payload, link in entries:
                info = tarfile.TarInfo(name)
                if link is not None:
                    info.type = tarfile.SYMTYPE
                    info.linkname = link
                    archive.addfile(info)
                elif payload is None:
                    info.type = tarfile.DIRTYPE
                    info.size = 0
                    archive.addfile(info)
                else:
                    data = payload
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))

    def _compress(self, raw: Path, output: Path, codec: str) -> None:
        if codec == "zstd":
            with output.open("wb") as stream:
                result = subprocess.run(
                    ["zstd", "-q", "-c", str(raw)],
                    stdout=stream, stderr=subprocess.PIPE, check=False
                )
        else:
            with output.open("wb") as stream:
                result = subprocess.run(
                    ["xz", "-c", str(raw)],
                    stdout=stream, stderr=subprocess.PIPE, check=False
                )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def _valid_entries(self):
        return [
            ("migration", None, None),
            ("migration/manifest.json", b"{}", None),
            ("migration/data-roots.json", b"[]", None),
            ("migration/restore.sh", b"#!/bin/sh\nexit 0\n", None),
            ("home", None, None),
            ("home/source-user", None, None),
            ("home/source-user/file.txt", b"payload", None),
            ("home/source-user/link", None, "file.txt"),
        ]

    def test_valid_zstd_archive_is_accepted_and_counted(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-valid-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            self._write_tar(raw, self._valid_entries())
            self._compress(raw, archive, "zstd")
            stats = restore_preflight.preflight_archive(archive, "zstd")
            self.assertGreaterEqual(stats["members"], 8)
            self.assertEqual(stats["symlinks"], 1)
            self.assertEqual(stats["files"], 4)

    def test_valid_xz_archive_is_accepted(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-xz-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.xz"
            self._write_tar(raw, self._valid_entries())
            self._compress(raw, archive, "xz")
            stats = restore_preflight.preflight_archive(archive, "xz")
            self.assertEqual(stats["symlinks"], 1)

    def test_parent_traversal_member_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-traversal-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            self._write_tar(raw, self._valid_entries() + [("../../outside.txt", b"bad", None)])
            self._compress(raw, archive, "zstd")
            with self.assertRaisesRegex(ValueError, "directory traversal"):
                restore_preflight.preflight_archive(archive, "zstd")

    def test_outward_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-symlink-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            entries = self._valid_entries() + [
                ("home/source-user/escape", None, "../../../outside-dir")
            ]
            self._write_tar(raw, entries)
            self._compress(raw, archive, "zstd")
            with self.assertRaisesRegex(ValueError, "link that leaves the archive"):
                restore_preflight.preflight_archive(archive, "zstd")

    def test_absolute_symlink_is_allowed_as_inert_external_reference(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-absolute-link-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            entries = self._valid_entries() + [
                ("home/source-user/DiskStation", None, "/mnt/diskstation")
            ]
            self._write_tar(raw, entries)
            self._compress(raw, archive, "zstd")
            stats = restore_preflight.preflight_archive(archive, "zstd")
            self.assertEqual(stats["external_symlinks"], 1)
            self.assertEqual(stats["symlinks"], 2)

    def test_archive_member_under_absolute_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-link-child-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            entries = self._valid_entries() + [
                ("home/source-user/DiskStation", None, "/mnt/diskstation"),
                ("home/source-user/DiskStation/file.txt", b"must-not-extract", None),
            ]
            self._write_tar(raw, entries)
            self._compress(raw, archive, "zstd")
            with self.assertRaisesRegex(ValueError, "under a symbolic link"):
                restore_preflight.preflight_archive(archive, "zstd")

    def test_outward_hardlink_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-hardlink-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT) as tf:
                for name in ("migration/manifest.json",
                             "migration/source-home-relative.txt",
                             "migration/restore.sh"):
                    info = tarfile.TarInfo(name)
                    data = b"data"
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
                hard = tarfile.TarInfo("home/source-user/escape")
                hard.type = tarfile.LNKTYPE
                hard.linkname = "../../../../outside.txt"
                tf.addfile(hard)
            self._compress(raw, archive, "zstd")
            with self.assertRaisesRegex(ValueError, "link that leaves the archive"):
                restore_preflight.preflight_archive(archive, "zstd")

    def test_missing_required_restore_metadata_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-metadata-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            self._write_tar(raw, [("home/source-user/file.txt", b"payload", None)])
            self._compress(raw, archive, "zstd")
            with self.assertRaisesRegex(ValueError, "required metadata missing"):
                restore_preflight.preflight_archive(archive, "zstd")

    def _required_metadata(self, tf: tarfile.TarFile) -> None:
        for name, data in (("migration/manifest.json", b"{}"),
                           ("migration/data-roots.json", b"[]"),
                           ("migration/restore.sh", b"#!/bin/sh\nexit 0\n")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    def _special_member_archive(self, root: Path, member_type: bytes, codec: str = "zstd") -> Path:
        raw = root / "special.tar"
        archive = root / ("special.tar.zst" if codec == "zstd" else "special.tar.xz")
        with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT) as tf:
            self._required_metadata(tf)
            special = tarfile.TarInfo("home/u/special")
            special.type = member_type
            special.devmajor = 1
            special.devminor = 3
            tf.addfile(special)
        self._compress(raw, archive, codec)
        return archive

    def test_fifo_member_is_accepted_and_counted(self):
        # TarInfo.isdev() is also true for FIFOs; a preserved named pipe must
        # not make the whole restoration fail.
        for codec in ("zstd", "xz"):
            with tempfile.TemporaryDirectory(prefix="mm-preflight-fifo-") as temp:
                info = tarfile.TarInfo("x")
                info.type = tarfile.FIFOTYPE
                self.assertTrue(info.isdev(), "Python semantics changed: isdev() no longer includes FIFO")
                archive = self._special_member_archive(Path(temp), tarfile.FIFOTYPE, codec)
                stats = restore_preflight.preflight_archive(archive, codec)
                self.assertEqual(stats["fifos"], 1)
                self.assertEqual(stats["files"], 3)

    def test_character_and_block_devices_are_still_rejected(self):
        for member_type in (tarfile.CHRTYPE, tarfile.BLKTYPE):
            with tempfile.TemporaryDirectory(prefix="mm-preflight-device-") as temp:
                archive = self._special_member_archive(Path(temp), member_type)
                with self.assertRaisesRegex(ValueError, "special device refused"):
                    restore_preflight.preflight_archive(archive, "zstd")

    def _sparse_member(self, tf: tarfile.TarFile, name: str, logical_size: int,
                       extents: list[tuple[int, int]]) -> None:
        """Write a GNU sparse 1.0 PAX member exactly like privileged_archive does."""
        map_entries = list(extents) + [(logical_size, 0)]
        map_text = (str(len(map_entries)) + "\n" + "".join(
            f"{offset}\n{length}\n" for offset, length in map_entries)).encode("ascii")
        padded = ((len(map_text) + 511) // 512) * 512
        payload = map_text + b"\0" * (padded - len(map_text))
        payload += b"".join(bytes([65 + index % 26]) * length
                            for index, (_offset, length) in enumerate(extents))
        info = tarfile.TarInfo(name)
        info.pax_headers = {
            "GNU.sparse.major": "1",
            "GNU.sparse.minor": "0",
            "GNU.sparse.name": name,
            "GNU.sparse.realsize": str(logical_size),
        }
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    def test_extracted_volume_counts_hardlinks_once_and_sparse_by_extents(self):
        logical = 50 * 1024 ** 3  # 50 GiB logical image, only 12 KiB of data
        extents = [(0, 4096), (10 * 1024 ** 3, 8192)]
        for codec in ("zstd", "xz"):
            with tempfile.TemporaryDirectory(prefix="mm-preflight-volume-") as temp:
                root = Path(temp)
                raw = root / "volume.tar"
                archive = root / ("volume.tar.zst" if codec == "zstd" else "volume.tar.xz")
                with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT) as tf:
                    self._required_metadata(tf)
                    directory = tarfile.TarInfo("home/u")
                    directory.type = tarfile.DIRTYPE
                    tf.addfile(directory)
                    big = b"Z" * 100_000
                    original = tarfile.TarInfo("home/u/original.bin")
                    original.size = len(big)
                    tf.addfile(original, io.BytesIO(big))
                    for index in range(3):
                        link = tarfile.TarInfo(f"home/u/hardlink-{index}.bin")
                        link.type = tarfile.LNKTYPE
                        link.linkname = "home/u/original.bin"
                        tf.addfile(link)
                    self._sparse_member(tf, "home/u/disk.img", logical, extents)
                self._compress(raw, archive, codec)
                stats = restore_preflight.preflight_archive(archive, codec)
                metadata = len(b"{}") + len(b"[]") + len(b"#!/bin/sh\nexit 0\n")
                self.assertEqual(stats["hardlinks"], 3)
                self.assertEqual(stats["sparse_files"], 1)
                self.assertEqual(stats["data_bytes"], metadata + 100_000 + 4096 + 8192)
                self.assertEqual(stats["logical_bytes"], metadata + 100_000 + logical)
                # Three 1-block metadata files, 25 blocks of data, 1+2 sparse
                # blocks and one directory block.
                self.assertEqual(stats["allocated_bytes"], 4096 * (3 + 25 + 3 + 1))
                self.assertLess(stats["allocated_bytes"], 1024 ** 2)

    def test_json_cli_reports_measured_volume(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-json-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            self._write_tar(raw, self._valid_entries())
            self._compress(raw, archive, "zstd")
            script = Path(restore_preflight.__file__).resolve()
            result = subprocess.run(
                [sys.executable, "-I", str(script), str(archive), "zstd", "--json"],
                capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            for key in ("data_bytes", "allocated_bytes", "logical_bytes", "fifos", "sparse_files"):
                self.assertIn(key, payload)
            self.assertGreater(payload["allocated_bytes"], 0)

    def test_manifest_totals_are_compared_and_setuid_setgid_are_reported(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-manifest-special-") as temp:
            root = Path(temp)
            raw = root / "archive.tar"
            archive = root / "archive.tar.zst"
            manifest = json.dumps({"backup_plan": {"files": 2, "bytes": 12345}}).encode()
            with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT) as tf:
                for name, data in (
                    ("migration/manifest.json", manifest),
                    ("migration/data-roots.json", b"[]"),
                    ("migration/restore.sh", b"#!/bin/sh\nexit 0\n"),
                    ("home/u/ordinary.txt", b"ordinary"),
                ):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
                setuid = tarfile.TarInfo("home/u/setuid-tool")
                setuid.mode = 0o4755
                payload = b"setuid"
                setuid.size = len(payload)
                tf.addfile(setuid, io.BytesIO(payload))
                setgid = tarfile.TarInfo("home/u/setgid-tool")
                setgid.mode = 0o2755
                payload = b"setgid"
                setgid.size = len(payload)
                tf.addfile(setgid, io.BytesIO(payload))
            self._compress(raw, archive, "zstd")
            stats = restore_preflight.preflight_archive(archive, "zstd")
        self.assertTrue(stats["manifest_available"])
        self.assertEqual(stats["manifest_source_files"], 2)
        self.assertEqual(stats["manifest_source_bytes"], 12345)
        self.assertEqual(stats["manifest_archive_files_delta"], stats["files"] + stats["hardlinks"] - 2)
        self.assertEqual(stats["manifest_archive_data_bytes_delta"], stats["data_bytes"] - 12345)
        self.assertIn("for information", stats["manifest_comparison_note"])
        self.assertEqual(stats["setuid_files"], 1)
        self.assertEqual(stats["setgid_files"], 1)
        self.assertEqual(stats["special_permission_paths"], ["home/u/setuid-tool", "home/u/setgid-tool"])

    def test_truncated_compressed_stream_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="mm-preflight-truncated-") as temp:
            archive = Path(temp) / "truncated.tar.zst"
            archive.write_bytes(b"not-a-valid-zstd-frame")
            with self.assertRaises(ValueError):
                restore_preflight.preflight_archive(archive, "zstd")


if __name__ == "__main__":
    unittest.main()
