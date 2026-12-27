import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine


class PackageSafetyTests(unittest.TestCase):
    def test_destination_inside_any_source_root_is_rejected_before_scan(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-recursive-dest-") as temp:
            source = Path(temp) / "source-root"
            destination = source / "backup-target"
            destination.mkdir(parents=True)
            with patch.object(engine, "filesystem_type", return_value="ext4"), \
                 patch.object(engine, "backup_roots", return_value=[source]), \
                 patch.object(engine, "backup_plan", side_effect=AssertionError("scan must not start")):
                with self.assertRaisesRegex(RuntimeError, "destination.*inside an included source folder"):
                    engine.create_backup(destination)

    def test_failed_archive_removes_partial_package_directory(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-partial-cleanup-") as temp:
            base = Path(temp)
            source = base / "source"
            destination = base / "destination"
            source.mkdir()
            destination.mkdir()
            plan = {
                "paths": [str(source)], "files": 1, "directories": 1, "bytes": 10,
                "symlinks": 0, "unreadable": 0, "human_size": "10 o",
                "compression_benchmark": {"profiles": {}},
                "compression_estimates": {
                    "standard": {"required_free_bytes": 0, "archive_bytes": 1,
                                 "archive_human": "1 o", "required_free_human": "1 o",
                                 "estimated_duration": "1 s", "ratio": 0.5}
                }
            }
            with patch.object(engine, "filesystem_type", return_value="ext4"), \
                 patch.object(engine, "backup_roots", return_value=[source]), \
                 patch.object(engine, "backup_plan", return_value=plan), \
                 patch.object(engine, "scan_system", return_value={}), \
                 patch.object(engine, "write_metadata", side_effect=lambda stage, report: (stage / "migration").mkdir()), \
                 patch.object(engine, "export_docker", return_value={"warnings": []}), \
                 patch.object(engine, "start_privileged_archive_session", return_value=None), \
                 patch.object(engine, "create_archive_as_root", side_effect=RuntimeError("simulated archive failure")):
                with self.assertRaisesRegex(RuntimeError, "simulated archive failure"):
                    engine.create_backup(destination)
            self.assertEqual(list(destination.glob("Mint-Migration-*")), [])

    def test_create_backup_preflights_roots_and_capacity_before_admin_authorization(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-auth-first-") as temp:
            base=Path(temp)
            destination=base/"usb"
            destination.mkdir()
            source=base/"source"
            source.mkdir()
            events=[]
            def auth(*_args):
                events.append("authentication")
                return None
            def plan(*_args,**_kwargs):
                events.append("backup-plan")
                raise RuntimeError("stop after confirming order")
            with patch.object(engine,"filesystem_type",return_value="ext4"), \
                 patch.object(engine,"backup_roots",return_value=[source]), \
                 patch.object(engine,"start_privileged_archive_session",side_effect=auth), \
                 patch.object(engine,"backup_plan",side_effect=plan):
                with self.assertRaisesRegex(RuntimeError,"stop after confirming order"):
                    engine.create_backup(destination)
            self.assertEqual(events,["backup-plan"])

    def test_insufficient_free_space_refuses_before_creating_package_or_scanning(self):
        from collections import namedtuple
        with tempfile.TemporaryDirectory(prefix="mint-mm-no-space-") as temp:
            base=Path(temp)
            destination=base/"usb"
            destination.mkdir()
            source=base/"source"
            source.mkdir()
            estimate={
                "required_free_bytes":10_000_000,
                "archive_bytes":1_000_000,
                "archive_human":"1 MB",
                "required_free_human":"10 MB",
                "estimated_duration":"1 s",
                "ratio":0.5
            }
            plan={
                "paths":[str(source)],"files":1,"directories":1,"bytes":10,
                "symlinks":0,"unreadable":0,"human_size":"10 o",
                "compression_benchmark":{"profiles":{}},
                "compression_estimates":{"standard":estimate}
            }
            DiskUsage=namedtuple("DiskUsage","total used free")
            with patch.object(engine,"filesystem_type",return_value="ext4"), \
                 patch.object(engine,"backup_roots",return_value=[source]), \
                 patch.object(engine,"backup_plan",return_value=plan), \
                 patch.object(engine.shutil,"disk_usage",return_value=DiskUsage(10_000_000,9_999_999,1)), \
                 patch.object(engine,"start_privileged_archive_session",return_value=None), \
                 patch.object(engine,"scan_system",side_effect=AssertionError("system scan must not start")):
                with self.assertRaisesRegex(RuntimeError,"Not enough free space"):
                    engine.create_backup(destination,{"compression_profile":"standard"})
            self.assertEqual(list(destination.iterdir()),[])

    def test_truncated_compressed_archive_is_rejected_and_package_removed(self):
        import hashlib
        with tempfile.TemporaryDirectory(prefix="mint-mm-truncated-archive-") as temp:
            base=Path(temp)
            source=base/"source"
            source.mkdir()
            destination=base/"usb"
            destination.mkdir()
            estimate={
                "required_free_bytes":1,"archive_bytes":10,
                "archive_human":"10 o","required_free_human":"1 o",
                "estimated_duration":"1 s","ratio":0.5
            }
            plan={
                "paths":[str(source)],"files":1,"directories":1,"bytes":10,
                "symlinks":0,"unreadable":0,"human_size":"10 o",
                "compression_benchmark":{"profiles":{}},
                "compression_estimates":{"standard":estimate}
            }
            def prepare_stage(stage,report):
                (stage/"migration").mkdir(parents=True,exist_ok=True)
            def corrupt_archive(stage,roots,archive,warnings_path,callback=None,
                                total_files=1,compression="standard"):
                Path(archive).write_bytes(b"\\x28\\xb5\\x2f\\xfdTRUNCATED")
                Path(warnings_path).write_text("[]")
                return {"files":1,"warnings":0}
            with patch.object(engine,"filesystem_type",return_value="ext4"), \
                 patch.object(engine,"backup_roots",return_value=[source]), \
                 patch.object(engine,"backup_plan",return_value=plan), \
                 patch.object(engine.shutil,"disk_usage",return_value=type("D",(),{"free":10**12})()), \
                 patch.object(engine,"scan_system",return_value={}), \
                 patch.object(engine,"export_docker",return_value={"warnings":[],"containers_stopped":[]}), \
                 patch.object(engine,"write_metadata",side_effect=prepare_stage), \
                 patch.object(engine, "start_privileged_archive_session", return_value=None), \
                 patch.object(engine,"create_archive_as_root",side_effect=corrupt_archive):
                with self.assertRaisesRegex(RuntimeError,"Archive unreadable"):
                    engine.create_backup(destination,{"compression_profile":"standard"})
            self.assertEqual(list(destination.iterdir()),[],
                             "An invalid/truncated archive left a package that could look complete.")

if __name__ == "__main__":
    unittest.main()
