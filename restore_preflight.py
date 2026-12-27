#!/usr/bin/env python3
"""Preflight a migration TAR before unprivileged extraction.

Validates the compressed stream, archive member paths, and link targets. It
never extracts files and rejects absolute member paths, parent traversal,
outward relative links, links used as archive directories, character/block
devices, and archives missing required migration metadata. FIFOs (named pipes)
are accepted because the archiver preserves them. Absolute symlinks may be
retained as external references only when no archive member is nested below them.

It also measures the volume that extraction will really write: regular file
payloads are counted once (hardlink members add no data), GNU sparse members
are counted by their data extents rather than their logical size, and an
allocation estimate rounded to filesystem blocks is returned so restore scripts
can check free space before creating any destination directory.
"""
from __future__ import annotations

import argparse
import json
import posixpath
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

# Allocation granularity used for the free-space estimate. Most Linux
# filesystems (ext4, btrfs, xfs) allocate 4 KiB blocks; directories consume at
# least one block each. Inline/tail packing can only make reality smaller.
ALLOCATION_BLOCK = 4096


def _allocated(size: int) -> int:
    if size <= 0:
        return 0
    return ((size + ALLOCATION_BLOCK - 1) // ALLOCATION_BLOCK) * ALLOCATION_BLOCK


def _sparse_data_bytes(member: tarfile.TarInfo) -> int | None:
    """Return the physical data bytes of a GNU sparse member, or None if not sparse.

    Only the extent map is inspected; nothing proportional to the logical size
    is allocated, so a multi-terabyte sparse image costs no memory here.
    """
    sparse = getattr(member, "sparse", None)
    if sparse is None:
        return None
    total = 0
    for offset, length in sparse:
        if offset < 0 or length < 0:
            raise ValueError(f"invalid sparse map: {member.name!r}")
        total += length
    return total


def safe_member_path(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("empty or invalid member name")
    if name.startswith("/"):
        raise ValueError(f"absolute path refused: {name!r}")
    parts = name.split("/")
    if any(part == ".." for part in parts):
        raise ValueError(f"directory traversal refused: {name!r}")
    normalized = posixpath.normpath(name)
    if normalized in ("", ".", "..") or normalized.startswith("../"):
        raise ValueError(f"member path outside the root refused: {name!r}")
    return normalized


def safe_link_target(member_path: str, linkname: str, hardlink: bool) -> tuple[str, bool]:
    if not isinstance(linkname, str) or not linkname or "\x00" in linkname:
        raise ValueError(f"empty or invalid link target for {member_path!r}")
    if linkname.startswith("/"):
        if hardlink:
            raise ValueError(f"absolute hard link refused: {member_path!r} -> {linkname!r}")
        # Absolute symlinks are kept as inert external references. No TAR
        # member may be nested below their path, so extraction never follows them.
        return linkname, True
    if hardlink:
        base = linkname
    else:
        base = posixpath.join(posixpath.dirname(member_path), linkname)
    normalized = posixpath.normpath(base)
    if normalized in ("", ".", "..") or normalized.startswith("../"):
        raise ValueError(f"link that leaves the archive refused: {member_path!r} -> {linkname!r}")
    return normalized, False


def _parent_members(member_path: str) -> set[str]:
    parts = member_path.split("/")
    return {"/".join(parts[:index]) for index in range(1, len(parts))}


def preflight_archive(archive: Path, codec: str) -> dict[str, object]:
    if codec not in {"zstd", "xz"}:
        raise ValueError("unsupported codec")
    command = ["zstd", "-dc", "--", str(archive)] if codec == "zstd" else ["xz", "-dc", "--", str(archive)]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert process.stdout is not None
    assert process.stderr is not None
    members = files = directories = symlinks = external_symlinks = hardlinks = fifos = 0
    sparse_files = 0
    data_bytes = 0          # bytes of file content written by extraction
    logical_bytes = 0       # apparent size (sparse files at their logical size)
    allocated_bytes = 0     # data rounded to blocks + one block per directory
    setuid_files = setgid_files = 0
    special_permission_paths: list[str] = []
    manifest_available = False
    manifest_source_files = manifest_source_bytes = 0
    manifest_oversized = False
    manifest_limit = 16 * 1024 * 1024
    required = {
        "migration/manifest.json",
        "migration/data-roots.json",
        "migration/restore.sh",
    }
    seen: set[str] = set()
    parent_members: set[str] = set()
    symlink_paths: set[str] = set()
    hardlink_targets: list[tuple[str, str]] = []
    member_types: dict[str, str] = {}
    parse_error: Exception | None = None
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as tf:
            for member in tf:
                member_path = safe_member_path(member.name)
                if member_path in seen:
                    raise ValueError(f"duplicate member refused: {member_path!r}")
                seen.add(member_path)
                parent_members.update(_parent_members(member_path))
                members += 1
                if member.isdir():
                    directories += 1
                    allocated_bytes += ALLOCATION_BLOCK
                    member_types[member_path] = "directory"
                elif member.issym():
                    _target, external = safe_link_target(member_path, member.linkname, hardlink=False)
                    symlinks += 1
                    symlink_paths.add(member_path)
                    member_types[member_path] = "symlink"
                    external_symlinks += int(external)
                elif member.islnk():
                    target, _external = safe_link_target(member_path, member.linkname, hardlink=True)
                    hardlinks += 1
                    hardlink_targets.append((member_path, target))
                    member_types[member_path] = "hardlink"
                elif member.isfifo():
                    # TarInfo.isdev() is true for FIFOs too: test FIFOs first so
                    # named pipes preserved by the archiver are not rejected.
                    fifos += 1
                    member_types[member_path] = "fifo"
                elif member.ischr() or member.isblk() or member.isdev():
                    raise ValueError(f"special device refused: {member_path!r}")
                elif member.isfile():
                    files += 1
                    member_types[member_path] = "file"
                    has_setuid = bool(member.mode & stat.S_ISUID)
                    has_setgid = bool(member.mode & stat.S_ISGID)
                    setuid_files += int(has_setuid)
                    setgid_files += int(has_setgid)
                    if (has_setuid or has_setgid) and len(special_permission_paths) < 100:
                        special_permission_paths.append(member_path)
                    if member_path == "migration/manifest.json":
                        # Stream the manifest with a hard memory cap. A very
                        # large manifest is still drained safely, but skipped
                        # for comparison rather than allocating unbounded RAM.
                        extracted = tf.extractfile(member)
                        if extracted is not None:
                            manifest_data = bytearray()
                            manifest_size = 0
                            oversized = False
                            while True:
                                chunk = extracted.read(64 * 1024)
                                if not chunk:
                                    break
                                manifest_size += len(chunk)
                                if manifest_size <= manifest_limit and not oversized:
                                    manifest_data.extend(chunk)
                                else:
                                    oversized = True
                                    manifest_data.clear()
                            if not oversized:
                                try:
                                    manifest = json.loads(bytes(manifest_data).decode("utf-8"))
                                    plan = manifest.get("backup_plan", {}) if isinstance(manifest, dict) else {}
                                    if isinstance(plan, dict):
                                        manifest_source_files = max(0, int(plan.get("files", 0) or 0))
                                        manifest_source_bytes = max(0, int(plan.get("bytes", 0) or 0))
                                        manifest_available = bool(manifest_source_files or manifest_source_bytes)
                                except (UnicodeDecodeError, ValueError, TypeError):
                                    manifest_available = False
                            else:
                                manifest_oversized = True
                    if member.size < 0:
                        raise ValueError(f"invalid member size: {member_path!r}")
                    sparse_bytes = _sparse_data_bytes(member)
                    logical_bytes += member.size
                    if sparse_bytes is None:
                        data_bytes += member.size
                        allocated_bytes += _allocated(member.size)
                    else:
                        sparse_files += 1
                        data_bytes += sparse_bytes
                        allocated_bytes += sum(_allocated(length) for _offset, length in member.sparse)
                else:
                    raise ValueError(f"unsupported TAR type: {member_path!r}")
        process.stdout.read()
    except Exception as exc:
        parse_error = exc
        process.kill()
    finally:
        try:
            process.stdout.close()
        except OSError:
            pass
    stderr = process.stderr.read().decode("utf-8", "replace")
    process.stderr.close()
    return_code = process.wait()
    if parse_error is not None:
        raise ValueError(f"TAR archive refused or unreadable: {parse_error}") from parse_error
    if return_code != 0:
        raise ValueError(f"Invalid {codec} stream (code {return_code}): {stderr[-800:]}")
    unsafe_children = sorted(symlink_paths & parent_members)
    if unsafe_children:
        raise ValueError(
            "member of the archive located under a symbolic link refused: "
            + ", ".join(unsafe_children[:10])
        )
    for link_path, target in hardlink_targets:
        if target not in seen or member_types.get(target) != "file":
            raise ValueError(f"hard link target missing or not a regular file: {link_path!r} -> {target!r}")
    missing = sorted(required - seen)
    if missing:
        raise ValueError("required metadata missing: " + ", ".join(missing))
    return {
        "members": members,
        "files": files,
        "directories": directories,
        "symlinks": symlinks,
        "external_symlinks": external_symlinks,
        "hardlinks": hardlinks,
        "fifos": fifos,
        "sparse_files": sparse_files,
        "data_bytes": data_bytes,
        "logical_bytes": logical_bytes,
        "allocated_bytes": allocated_bytes,
        "setuid_files": setuid_files,
        "setgid_files": setgid_files,
        "special_permission_paths": special_permission_paths,
        "manifest_available": manifest_available,
        "manifest_oversized": manifest_oversized,
        "manifest_source_files": manifest_source_files,
        "manifest_source_bytes": manifest_source_bytes,
        "manifest_archive_files_delta": (files + hardlinks - manifest_source_files) if manifest_available else None,
        "manifest_archive_data_bytes_delta": (data_bytes - manifest_source_bytes) if manifest_available else None,
        "manifest_comparison_note": (
            "Comparison for information: the source manifest is an estimate made before the export; "
            "the Docker layers are measured by their image size, while docker save archives the "
            "transport layers; sparse files are counted by their extents, the security "
            "exclusions are applied and hard links are counted only once."
            if manifest_available else
            ("Manifest too large for the bounded comparison (16 MiB)." if manifest_oversized
             else "Source totals missing, or manifest that cannot be interpreted.")
        ),
    }

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("codec", choices=("zstd", "xz"))
    parser.add_argument("--json", action="store_true",
                        help="write only the structured result on stdout")
    args = parser.parse_args()
    try:
        stats = preflight_archive(args.archive, args.codec)
    except Exception as exc:
        print(f"Archive refused before the extraction: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, sort_keys=True))
    else:
        print(
            "TAR check passed: "
            f"{stats['members']} entries, {stats['files']} files, "
            f"{stats['symlinks']} symbolic links "
            f"({stats['external_symlinks']} external absolute links kept as references), "
            f"{stats['hardlinks']} hard links, {stats['fifos']} FIFOs; "
            f"estimated volume to write: {stats['allocated_bytes']} bytes "
            f"({stats['data_bytes']} bytes of data, {stats['sparse_files']} sparse files)."
        )
        if stats["manifest_available"]:
            print(
                "Comparison with the manifest (for information): "
                f"{stats['manifest_source_files']} source files, "
                f"{stats['manifest_source_bytes']} bytes declared; "
                f"difference of the archive: {stats['manifest_archive_data_bytes_delta']} bytes."
            )
        if stats["setuid_files"] or stats["setgid_files"]:
            print(
                "WARNING: files with special permissions detected: "
                f"{stats['setuid_files']} setuid, {stats['setgid_files']} setgid. "
                "Check that they are needed before the restoration."
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
