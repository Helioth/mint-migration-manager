#!/usr/bin/env python3
"""Persistent, private SQLite store for the incremental migration inventory."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

# 4: the whole home folder, items that are not included, and system configuration.
# 5: reasons and labels in English; an analysis saved by a French version is made again.
SCHEMA_VERSION = 5


def _stored(number):
    """Device and inode numbers use 64 bits without sign, SQLite integers have one: same bits, signed."""
    number = int(number)
    return number - 2 ** 64 if number >= 2 ** 63 else number


def _loaded(number):
    number = int(number)
    return number + 2 ** 64 if number < 0 else number


def _busy(error):
    """True when another window holds the database: it is sound, and must stay where it is."""
    code = getattr(error, "sqlite_errorcode", None)
    if code is None:        # Python 3.10 only gives the text of SQLite
        return isinstance(error, sqlite3.OperationalError) and "locked" in str(error)
    return code & 0xFF in (5, 6)        # SQLITE_BUSY, SQLITE_LOCKED


class InventoryStore:
    """Persist file metadata and the latest machine/software profile locally.

    File contents are never stored here. The database contains paths, inode and
    stat metadata, category membership, and the report used to build an archive.
    """

    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser()

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass
        old_umask = os.umask(0o077)
        try:
            connection = sqlite3.connect(str(self.path), timeout=30)
        finally:
            os.umask(old_umask)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS files (
                path BLOB PRIMARY KEY,
                device INTEGER NOT NULL,
                inode INTEGER NOT NULL,
                payload_size INTEGER NOT NULL,
                groups_json TEXT NOT NULL,
                stat_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                ctime_ns INTEGER NOT NULL,
                last_seen_generation INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS files_inode_idx ON files(device, inode);
            """
        )
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        return connection

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=True, separators=(",", ":"), default=str)

    def _quarantine(self):
        """Preserve an unreadable or incompatible database before rebuilding it."""
        if not self.path.exists():
            return
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        target = self.path.with_name(f"{self.path.name}.invalid-{stamp}")
        try:
            os.replace(self.path, target)
            # One copy is enough to look into a problem; each holds megabytes.
            for older in self.path.parent.glob(f"{self.path.name}.invalid-*"):
                if older != target and not older.is_symlink():
                    older.unlink(missing_ok=True)
            try:
                target.chmod(0o600)
            except OSError:
                pass
        except OSError:
            pass

    def load(self):
        """Return the previous report/cache, or None when no valid snapshot exists."""
        if not self.path.is_file():
            return None
        connection = None
        try:
            connection = self._connect()
            metadata = {
                row["key"]: row["value"]
                for row in connection.execute("SELECT key, value FROM metadata")
            }
            if int(metadata.get("schema_version", "0")) != SCHEMA_VERSION:
                connection.close()
                connection = None
                self._quarantine()
                return None
            report = json.loads(metadata["report_json"])
            payload = json.loads(metadata["payload_json"])
            if not isinstance(report, dict) or not isinstance(payload, dict):
                return None
            entries = []
            inode_sizes = {}
            fingerprints = {}
            for row in connection.execute(
                "SELECT path, device, inode, payload_size, groups_json, "
                "stat_size, mtime_ns, ctime_ns FROM files ORDER BY path"
            ):
                identity = (_loaded(row["device"]), _loaded(row["inode"]))
                size = int(row["payload_size"])
                groups = frozenset(json.loads(row["groups_json"]))
                raw_path = row["path"]
                path = os.fsdecode(raw_path) if isinstance(raw_path, bytes) else str(raw_path)
                entries.append((path, identity, size, groups))
                inode_sizes.setdefault(identity, size)
                fingerprints[path] = (
                    *identity, int(row["stat_size"]),
                    int(row["mtime_ns"]), int(row["ctime_ns"]),
                )
            cache = dict(payload)
            cache.update({
                "entries": entries,
                "inode_sizes": inode_sizes,
                "fingerprints": fingerprints,
                "incremental": {},
            })
            details = {
                "updated_at": metadata.get("updated_at", ""),
                "generation": int(metadata.get("generation", "0")),
                "file_count": len(entries),
                "delta": json.loads(metadata.get("delta_json", "{}")),
            }
            return {"report": report, "inventory": cache, "metadata": details}
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            if connection is not None:
                connection.close()
                connection = None
            if not _busy(exc):
                self._quarantine()
            return None
        finally:
            if connection is not None:
                connection.close()

    def save(self, report, cache, updated_at=None):
        """Commit a new scan as an UPSERT delta and prune entries no longer seen."""
        if not isinstance(report, dict) or not isinstance(cache, dict):
            raise TypeError("A valid report and a valid inventory are required.")
        updated_at = updated_at or datetime.now().astimezone().isoformat(timespec="seconds")
        payload = {
            key: value for key, value in cache.items()
            if key not in {"entries", "inode_sizes", "fingerprints", "incremental"}
        }
        entries = cache.get("entries", [])
        fingerprints = cache.get("fingerprints", {})
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            old_meta = {
                row["key"]: row["value"]
                for row in connection.execute("SELECT key, value FROM metadata")
            }
            generation = int(old_meta.get("generation", "0")) + 1
            previous = {
                os.fsdecode(row["path"]) if isinstance(row["path"], bytes) else str(row["path"]): (
                    int(row["device"]), int(row["inode"]), int(row["payload_size"]),
                    row["groups_json"], int(row["stat_size"]), int(row["mtime_ns"]),
                    int(row["ctime_ns"]),
                )
                for row in connection.execute(
                    "SELECT path, device, inode, payload_size, groups_json, "
                    "stat_size, mtime_ns, ctime_ns FROM files"
                )
            }
            current_paths = set()
            counts = {"new": 0, "changed": 0, "unchanged": 0}
            for path, identity, size, groups in entries:
                path = str(path)
                device, inode = _stored(identity[0]), _stored(identity[1])
                fingerprint = fingerprints.get(path, (device, inode, int(size), 0, 0))
                stat_size = int(fingerprint[2])
                mtime_ns = int(fingerprint[3])
                ctime_ns = int(fingerprint[4])
                groups_json = self._json(sorted(str(x) for x in groups))
                row_value = (
                    device, inode, int(size), groups_json, stat_size, mtime_ns, ctime_ns
                )
                old = previous.get(path)
                if old is None:
                    counts["new"] += 1
                elif old == row_value:
                    counts["unchanged"] += 1
                else:
                    counts["changed"] += 1
                current_paths.add(path)
                connection.execute(
                    """
                    INSERT INTO files (
                        path, device, inode, payload_size, groups_json, stat_size,
                        mtime_ns, ctime_ns, last_seen_generation
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        device=excluded.device, inode=excluded.inode,
                        payload_size=excluded.payload_size, groups_json=excluded.groups_json,
                        stat_size=excluded.stat_size, mtime_ns=excluded.mtime_ns,
                        ctime_ns=excluded.ctime_ns,
                        last_seen_generation=excluded.last_seen_generation
                    """,
                    (os.fsencode(path), *row_value, generation),
                )
            removed = connection.execute(
                "DELETE FROM files WHERE last_seen_generation < ?", (generation,)
            ).rowcount
            delta = {**counts, "removed": int(removed), "total": len(entries)}
            stored = {
                "schema_version": str(SCHEMA_VERSION),
                "generation": str(generation),
                "updated_at": updated_at,
                "file_count": str(len(entries)),
                "delta_json": self._json(delta),
                "report_json": self._json(report),
                "payload_json": self._json(payload),
            }
            connection.executemany(
                "INSERT INTO metadata(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                list(stored.items()),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        return {
            "updated_at": updated_at,
            "generation": generation,
            "file_count": len(entries),
            "delta": delta,
        }
