import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import engine
import privileged_archive


class PackageRestoreRoundTripTests(unittest.TestCase):
    def _report(self):
        return {
            "version": engine.APP_VERSION,
            "timestamp": "2026-12-09T00:00:00+01:00",
            "duration_seconds": 0.1,
            "system": {
                "distribution": "QA sandbox",
                "version": "22.3",
                "architecture": "x86_64",
                "snap": [],
            },
            "summary": {},
            "packages": {
                "dpkg": [],
                "apt_manual": [],
                "flatpak": [],
                "pipx": {},
                "pip_global": [],
                "npm_global": [],
                "cargo": [],
                "vscode": [],
                "ollama": ["NAME ID SIZE MODIFIED"],
                "snap": [],
            },
            "docker": {
                "available": False,
                "containers": [],
                "images": [],
                "volumes": [],
                "networks": [],
                "container_inspect": [],
                "volume_inspect": [],
                "warnings": [],
            },
            "virtual_machines": {
                "available": False,
                "guests": [],
                "pools": [],
                "storage": [],
                "warnings": [],
                "domain_xml": [],
                "pool_xml": [],
                "disk_files": [],
            },
            "system_profile": {
                "schema_version": 1,
                "source": {"distribution": "QA sandbox"},
                "session": {"desktop": "X-Cinnamon"},
                "time": {"timezone": "Europe/Zurich", "ntp_enabled": True},
                "locale": {"lang": "fr_CH.UTF-8"},
                "desktop_settings": {"files": {}},
                "theme_assets": [],
                "wallpaper_assets": [],
                "services": {},
                "_dconf_exports": {},
            },
            "software_catalog": {
                "schema_version": 1,
                "items": [],
                "counts_by_installer": {},
                "requires_manual_review": [],
                "discovery_policy": "test",
            },
            "migration_options": {
                "personal_data": True,
                "theme_assets": False,
                "local_applications": False,
                "docker_images": False,
                "vm_disks": False,
                "waydroid_data": False,
            },
            "desktop_launchers": [],
            "local_executables": [],
            "system_reference_files": [],
            "configuration_locations": [],
            "coverage": {},
            "warnings": [],
        }

    def _plan(self, source, profile):
        stats = {
            "files": 3,
            "directories": 2,
            "bytes": 1024 * 1024,
            "symlinks": 0,
            "unreadable": 0,
            "by_root": [],
            "extensions": {".txt": 2, ".bin": 1},
        }
        benchmark = {
            "standard": {
                "label": engine.COMPRESSION_PROFILES["standard"]["label"],
                "codec": "zstd",
                "level": "3",
                "ratio": 0.50,
                "throughput_bytes_second": 20 * 1024 * 1024,
                "throughput_human": "20.0 MB/s",
            },
            "high": {
                "label": engine.COMPRESSION_PROFILES["high"]["label"],
                "codec": "xz",
                "level": "6",
                "ratio": 0.45,
                "throughput_bytes_second": 5 * 1024 * 1024,
                "throughput_human": "5.0 MB/s",
            },
            "very_high": {
                "label": engine.COMPRESSION_PROFILES["very_high"]["label"],
                "codec": "xz",
                "level": "9e",
                "ratio": 0.44,
                "throughput_bytes_second": 2 * 1024 * 1024,
                "throughput_human": "2.0 MB/s",
            },
        }
        estimates = engine.estimate_compression(stats, benchmark, 0)
        return {
            "paths": [str(source)],
            **stats,
            "human_size": engine.human_bytes(stats["bytes"]),
            "compression_benchmark": {
                "sample_bytes": 1024 * 1024,
                "sample_human": "1.0 MB",
                "profiles": benchmark,
            },
            "docker_estimate": {
                "total_bytes": 0,
                "total_human": "0.0 o",
                "images_count": 0,
                "volumes_count": 0,
            },
            "compression_estimates": estimates,
            "encrypted": False,
            "warnings": [],
        }

    def _make_backup(self, source, destination, profile):
        report=self._report()
        entries=[]
        inode_sizes={}
        for path in source.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            st=path.stat()
            identity=(st.st_dev,st.st_ino)
            size=engine.inventory_file_bytes(path,st)
            inode_sizes[identity]=size
            entries.append((str(path),identity,size,frozenset({"personal_data"})))
        cache={
            "entries":entries,
            "inode_sizes":inode_sizes,
            "root_groups":{
                key:([str(source)] if key=="personal_data" else [])
                for key in engine.MIGRATION_OPTION_ORDER
            },
            "root_is_dir":{str(source):True},
            "unreadable":{key:0 for key in engine.MIGRATION_OPTION_ORDER},
            "extra_bytes":{key:0 for key in engine.MIGRATION_OPTION_ORDER},
            "extra_files":{key:0 for key in engine.MIGRATION_OPTION_ORDER},
            "docker_estimate":{"images_bytes":0,"images_count":0,
                               "volumes_bytes":0,"volumes_count":0,
                               "volume_details":[],"bind_details":[]},
            "docker_meta":report["docker"],
            "vm_meta":report["virtual_machines"],
            "software_catalog":report["software_catalog"],
            "system_profile":report["system_profile"],
        }

        def fake_archiver(stage, roots, archive, warnings_path, callback=None,
                          total_files=1, compression="standard"):
            return privileged_archive.create_archive(
                stage, roots, archive, warnings_path,
                os.getuid(), os.getgid(), compression,
            )

        options={
            "compression_profile":profile,
            "personal_data":True,
            "include_downloads":False,
            "theme_assets":False,
            "local_applications":False,
            "docker_images":False,
            "vm_disks":False,
            "waydroid_data":False,
        }
        with patch.object(engine,"scan_system",
                          side_effect=AssertionError("second system/software scan attempted")), \
             patch.object(engine,"backup_plan",
                          side_effect=AssertionError("second filesystem plan attempted")), \
             patch.object(engine,"backup_roots",
                          side_effect=AssertionError("roots recalculated outside cache")), \
             patch.object(engine,"filesystem_type",return_value="ext4"), \
             patch.object(engine,"start_privileged_archive_session",return_value=None), \
             patch.object(engine,"create_archive_as_root",side_effect=fake_archiver):
            return engine.create_backup(
                destination,options,precomputed_report=report,migration_inventory=cache
            )

    def test_real_packages_extract_without_local_overwrite_for_zstd_and_xz(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-roundtrip-") as temporary:
            base = Path(temporary)
            restore_home = base / "restore-home"
            restore_home.mkdir()
            existing = restore_home / "collision.txt"
            existing.write_text("old-version\n")
            source = Path.home() / f".mint-migration-qa-{uuid.uuid4().hex}"
            source.mkdir()
            try:
                (source / ".hidden-settings").write_text("hidden-setting=preserved\n")
                (source / "collision.txt").write_text("new-version\n")
                (source / "binary.dat").write_bytes(bytes(range(256)) * 256)
                config = source / ".config" / "sample-app"
                config.mkdir(parents=True)
                (config / "settings.ini").write_text("[sample]\nvalue=restored\n")

                for profile in ("standard", "high"):
                    destination = base / f"destination-{profile}"
                    destination.mkdir()
                    package = self._make_backup(source, destination, profile)
                    package_dir = Path(package["directory"])
                    archive = Path(package["archive"])
                    info = package_dir / "RESTORE-INFO"

                    self.assertTrue(archive.is_file())
                    self.assertTrue((info / "SHA256SUMS.txt").is_file())
                    self.assertTrue((info / "SOFTWARE-CATALOG.md").is_file())
                    self.assertEqual(
                        {item.name for item in package_dir.iterdir()},
                        {"RESTORE.sh", "RESTORE-INFO", archive.name},
                    )

                    listing_command = (
                        ["tar", "--zstd", "-tf", str(archive)]
                        if profile == "standard"
                        else ["tar", "-Jtf", str(archive)]
                    )
                    listing = subprocess.run(
                        listing_command, capture_output=True, text=True, check=False
                    )
                    self.assertEqual(listing.returncode, 0, listing.stderr)
                    members = set(listing.stdout.splitlines())
                    self.assertIn("migration/restore.sh", members)
                    self.assertIn("migration/manifest.json", members)
                    self.assertIn("migration/software/SOFTWARE-CATALOG.json", members)
                    self.assertIn("migration/data-roots.json", members)
                    self.assertIn("migration/packages/apt-manual.txt", members)
                    self.assertTrue(any(name.endswith("/.hidden-settings") for name in members))
                    self.assertTrue(any(name.endswith("/collision.txt") for name in members))
                    self.assertTrue(any("/.config/sample-app/settings.ini" in name for name in members))
                    self.assertFalse(any("/.cache/" in name for name in members))
                    self.assertFalse(any(name.startswith("etc/") for name in members))
                    self.assertFalse(any(name.startswith("usr/") for name in members))

                    extract_command = (
                        ["tar", "--zstd", "-xOf", str(archive), "migration/restore.sh"]
                        if profile == "standard"
                        else ["tar", "-JxOf", str(archive), "migration/restore.sh"]
                    )
                    marker = subprocess.run(
                        extract_command, capture_output=True, text=True, check=False
                    )
                    self.assertEqual(marker.returncode, 0, marker.stderr)
                    self.assertNotIn("sudo ", marker.stdout)
                    self.assertNotIn("rsync", marker.stdout)
                    self.assertNotIn("--delete", marker.stdout)

                    extraction = base / f"inert-stage-{profile}"
                    (extraction / "migration").mkdir(parents=True)
                    (extraction / "migration" / "manifest.json").write_text("{}")
                    internal = extraction / "migration" / "restore.sh"
                    internal.write_text(marker.stdout)
                    ran = subprocess.run(
                        ["bash", str(internal)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                    self.assertIn("No data was applied", ran.stdout)
                    self.assertEqual(existing.read_text(), "old-version\n")

                    env = {
                        **os.environ,
                        "HOME": str(restore_home),
                        "DISPLAY": "",
                        "WAYLAND_DISPLAY": "",
                    }
                    quit_run = subprocess.run(
                        ["bash", str(package_dir / "RESTORE.sh")],
                        input="7\n",
                        text=True,
                        capture_output=True,
                        check=False,
                        env=env,
                        timeout=30,
                    )
                    self.assertEqual(quit_run.returncode, 0, quit_run.stdout + quit_run.stderr)
                    self.assertEqual(existing.read_text(), "old-version\n")
                    self.assertFalse(list(restore_home.glob(".mint-migration-before-restore-*")))
                    self.assertFalse(list(restore_home.glob("Mint-Restore-*")))

                    tampered = base / f"tampered-{profile}"
                    shutil.copytree(package_dir, tampered)
                    changed_archive = tampered / archive.name
                    with changed_archive.open("r+b") as stream:
                        stream.seek(-1, os.SEEK_END)
                        byte = stream.read(1)
                        stream.seek(-1, os.SEEK_END)
                        stream.write(bytes([byte[0] ^ 0x01]))
                    bad_run = subprocess.run(
                        ["bash", str(tampered / "RESTORE.sh")],
                        input="7\n",
                        text=True,
                        capture_output=True,
                        check=False,
                        env=env,
                        timeout=30,
                    )
                    self.assertNotEqual(bad_run.returncode, 0)
                    self.assertEqual(existing.read_text(), "old-version\n")
            finally:
                shutil.rmtree(source, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
