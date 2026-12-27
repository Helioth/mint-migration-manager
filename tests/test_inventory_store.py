import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine
from inventory_store import InventoryStore


class IncrementalInventoryStoreTests(unittest.TestCase):
    def _build(self, root, previous=None):
        report = {
            "docker": {},
            "virtual_machines": {"disk_files": []},
            "software_catalog": {},
            "system_profile": {},
            "summary": {},
        }

        def fake_roots(options, *args, **kwargs):
            return [root] if options.get("personal_data") else []

        def fake_command(args, *_args, **_kwargs):
            return 0, str(root / "Downloads"), ""

        with patch.object(engine, "HOME", root), \
             patch.object(engine, "backup_roots", side_effect=fake_roots), \
             patch.object(engine, "command", side_effect=fake_command), \
             patch.object(engine, "docker_payload_estimate", return_value={
                 "images_bytes": 0, "images_count": 0, "volume_details": [],
             }):
            inventory = engine.build_migration_inventory(
                report, previous_cache=previous
            )
        return report, inventory

    def test_database_round_trip_is_private_and_preserves_index(self):
        with tempfile.TemporaryDirectory(prefix="mm-inventory-db-") as temp:
            root = Path(temp) / "Documents"
            root.mkdir()
            file_path = root / "memo.txt"
            file_path.write_text("private document metadata only")
            report, inventory = self._build(root)

            database = Path(temp) / "state" / "inventory.sqlite3"
            store = InventoryStore(database)
            saved = store.save(report, inventory)
            loaded = store.load()

            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["report"]["summary"], report["summary"])
            self.assertEqual(loaded["inventory"]["entries"], inventory["entries"])
            self.assertEqual(loaded["metadata"]["generation"], 1)
            self.assertEqual(saved["delta"]["new"], 1)
            self.assertEqual(database.stat().st_mode & 0o777, 0o600)
            self.assertEqual(database.parent.stat().st_mode & 0o777, 0o700)

            connection = sqlite3.connect(database)
            try:
                stored_path, = connection.execute("SELECT path FROM files").fetchone()
            finally:
                connection.close()
            self.assertEqual(os.fsdecode(stored_path), str(file_path))
            self.assertNotIn(b"private document metadata only", database.read_bytes())

    def test_incremental_update_reuses_unchanged_and_prunes_deleted_files(self):
        with tempfile.TemporaryDirectory(prefix="mm-inventory-delta-") as temp:
            root = Path(temp) / "Documents"
            root.mkdir()
            unchanged = root / "unchanged.txt"
            changed = root / "changed.txt"
            removed = root / "removed.txt"
            unchanged.write_text("unchanged")
            changed.write_text("before")
            removed.write_text("to remove")

            store = InventoryStore(Path(temp) / "state" / "inventory.sqlite3")
            report1, inventory1 = self._build(root)
            first = store.save(report1, inventory1)
            self.assertEqual(first["delta"]["new"], 3)
            previous = store.load()["inventory"]

            changed.write_text("content changed and now longer")
            removed.unlink()
            (root / "added.txt").write_text("new file")

            with patch.object(
                engine, "inventory_file_bytes", wraps=engine.inventory_file_bytes
            ) as size_probe:
                report2, inventory2 = self._build(root, previous)
            self.assertEqual(inventory2["incremental"]["reused"], 1)
            self.assertEqual(inventory2["incremental"]["changed"], 1)
            self.assertEqual(inventory2["incremental"]["new"], 1)
            self.assertEqual(inventory2["incremental"]["deleted"], 1)
            self.assertEqual(size_probe.call_count, 2)

            second = store.save(report2, inventory2)
            self.assertEqual(second["generation"], 2)
            self.assertEqual(second["delta"], {
                "new": 1, "changed": 1, "unchanged": 1,
                "removed": 1, "total": 3,
            })
            reloaded = store.load()
            paths = {entry[0] for entry in reloaded["inventory"]["entries"]}
            self.assertEqual(paths, {
                str(unchanged), str(changed), str(root / "added.txt"),
            })

    def test_unreadable_subtree_is_not_misreported_as_deleted(self):
        with tempfile.TemporaryDirectory(prefix="mm-inventory-denied-") as temp:
            root = Path(temp) / "Documents"
            root.mkdir()
            old_file = root / "retained.txt"
            old_file.write_text("known payload")
            store = InventoryStore(Path(temp) / "state" / "inventory.sqlite3")
            report, first = self._build(root)
            store.save(report, first)
            previous = store.load()["inventory"]

            real_scandir = engine.os.scandir

            def denied_scandir(folder):
                if str(folder) == str(root):
                    raise PermissionError("simulated denied directory")
                return real_scandir(folder)

            with patch.object(engine.os, "scandir", side_effect=denied_scandir):
                report2, updated = self._build(root, previous)

            self.assertEqual(updated["incremental"]["deleted"], 0)
            self.assertEqual(updated["stale_unverified"], [str(old_file)])
            self.assertIn(str(old_file), {entry[0] for entry in updated["entries"]})

    def test_previous_root_policy_schema_is_quarantined_and_preserved(self):
        with tempfile.TemporaryDirectory(prefix="mm-inventory-policy-") as temp:
            database=Path(temp)/"inventory.sqlite3"
            store=InventoryStore(database)
            store.save({"summary":{"old_policy":True}},{
                "entries":[],"inode_sizes":{},"fingerprints":{},
            })
            connection=sqlite3.connect(database)
            try:
                connection.execute(
                    "UPDATE metadata SET value='1' WHERE key='schema_version'"
                )
                connection.commit()
            finally:
                connection.close()
            self.assertIsNone(store.load())
            self.assertFalse(database.exists())
            quarantined=list(Path(temp).glob("inventory.sqlite3.invalid-*"))
            self.assertEqual(len(quarantined),1)
            connection=sqlite3.connect(quarantined[0])
            try:
                old_schema=connection.execute(
                    "SELECT value FROM metadata WHERE key='schema_version'"
                ).fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(old_schema,"1")  # old policy is preserved, never reused
            self.assertTrue(quarantined[0].is_file())
            self.assertEqual(quarantined[0].stat().st_mode & 0o777,0o600)

    def test_unknown_schema_falls_back_to_a_new_scan(self):
        with tempfile.TemporaryDirectory(prefix="mm-inventory-schema-") as temp:
            database = Path(temp) / "inventory.sqlite3"
            store = InventoryStore(database)
            store.save({"summary": {}}, {
                "entries": [], "inode_sizes": {}, "fingerprints": {},
            })
            connection = sqlite3.connect(database)
            try:
                connection.execute(
                    "UPDATE metadata SET value='999' WHERE key='schema_version'"
                )
                connection.commit()
            finally:
                connection.close()
            self.assertIsNone(store.load())
            self.assertFalse(database.exists())
            quarantined = list(Path(temp).glob("inventory.sqlite3.invalid-*"))
            self.assertEqual(len(quarantined), 1)
            self.assertEqual(quarantined[0].stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
