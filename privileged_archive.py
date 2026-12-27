#!/usr/bin/python3
"""Privileged copy for Mint Migration Manager. Started only through pkexec."""
import argparse
import errno
import io
import json
import os
import posixpath
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

# The helper runs with `python3 -I -B`: no PYTHON* variable, no user site, no
# root-owned __pycache__ left in the program folder. Its own folder is added here.
sys.dont_write_bytecode = True
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import system_collector
from exclusion_policy import ExclusionPolicy


class ArchiveStreamAborted(Exception):
    """A member could not be streamed completely; the TAR stream is unusable.

    Deliberately not an OSError/RuntimeError subclass so per-path warning
    handlers can never swallow it: the whole archive must be abandoned.
    """


_ABORT_SIGNALS = []
# Set by the session reader when the window asks to cancel, or disappears.
_ABORT_REQUEST = threading.Event()
_ARCHIVE_STATE = threading.Lock()
_archive_running = False


def _raise_if_signalled():
    """Re-raise a termination request even if a handler upstream swallowed it."""
    if _ABORT_REQUEST.is_set():
        raise InterruptedError("Creation cancelled.")
    if _ABORT_SIGNALS:
        raise InterruptedError(f"Archive interrupted by the signal {_ABORT_SIGNALS[0]}.")


def _emit(line):
    """Write one protocol line; a window that is gone must not stop the clean-up.

    An interruption asked for by the window is not swallowed here: it must
    reach the archive loop.
    """
    try:
        print(line, flush=True)
    except InterruptedError:
        raise
    except (OSError, ValueError):
        pass


def _stream_position(tf):
    fileobj = getattr(tf, "fileobj", None)
    position = getattr(fileobj, "pos", None)  # tarfile._Stream (mode "w|")
    if isinstance(position, int):
        return position
    try:
        return fileobj.tell()
    except (AttributeError, OSError, ValueError):
        return None


def _write_member(tf, source, operation):
    """Run tf.add/tf.addfile; a failure once output started is never a warning.

    Errors before any byte of the member reached the TAR stream (lstat,
    permission denied on open, metadata filter) leave the stream consistent
    and stay per-path warnings. A short read, an I/O error on the body, a
    broken output pipe or a signal after the header was written would shift
    every following member, so the caller must abort and delete the archive.
    """
    offset_before = tf.offset
    position_before = _stream_position(tf)
    try:
        return operation()
    except InterruptedError:
        raise
    except BrokenPipeError as exc:
        raise ArchiveStreamAborted(
            f"Compression stream closed during the archive of {source}: {exc}") from exc
    except (OSError, tarfile.TarError, ValueError) as exc:
        if tf.offset != offset_before or _stream_position(tf) != position_before:
            raise ArchiveStreamAborted(
                f"Incomplete read or I/O error while writing {source} "
                f"into the archive ({exc}); archive abandoned to avoid a shifted TAR stream."
            ) from exc
        raise


def metadata_filter(source_path, warnings):
    """Preserve POSIX ACLs and UTF-8 xattrs using GNU/Schily PAX headers."""
    source_path = Path(source_path)

    def apply(member):
        # Check both the archive alias and the resolved source path. A directory
        # reached through a symlink can otherwise rename /etc/shadow to e.g.
        # home/backup-alias/shadow and bypass the sensitive-file exclusion.
        if ExclusionPolicy.forbidden("/" + member.name) or ExclusionPolicy.forbidden(source_path):
            return None
        try:
            st = os.stat(source_path, follow_symlinks=False)
            seconds, nanoseconds = divmod(st.st_mtime_ns, 1_000_000_000)
            # Override tarfile's float-derived timestamp with the exact nanosecond
            # value; GNU tar parses the PAX decimal without binary-float rounding.
            member.pax_headers["mtime"] = f"{seconds}.{nanoseconds:09d}"
        except InterruptedError:
            raise
        except OSError as exc:
            warnings.append({"path": str(source_path), "kind": "attribute",
                             "error": "The timestamps cannot be read: " + str(exc)})
        try:
            names = set(os.listxattr(source_path, follow_symlinks=False))
        except InterruptedError:
            raise
        except (OSError, NotImplementedError) as exc:
            warnings.append({"path": str(source_path), "kind": "attribute",
                             "error": "The extended attributes cannot be read: " + str(exc)})
            return member

        acl_access = "system.posix_acl_access" in names
        acl_default = "system.posix_acl_default" in names
        if acl_access or acl_default:
            try:
                result = subprocess.run(
                    ["getfacl", "--omit-header", "--numeric", "--absolute-names", str(source_path)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                    errors="replace", check=False
                )
                if result.returncode == 0:
                    lines = [line for line in result.stdout.splitlines()
                             if line and not line.startswith("#")]
                    access = [line for line in lines if not line.startswith("default:")]
                    default = [line[len("default:"):] for line in lines
                               if line.startswith("default:")]
                    if acl_access and access:
                        member.pax_headers["SCHILY.acl.access"] = "\n".join(access) + "\n"
                    if acl_default and default:
                        member.pax_headers["SCHILY.acl.default"] = "\n".join(default) + "\n"
                else:
                    warnings.append({"path": str(source_path), "kind": "attribute",
                                     "error": "ACL could not be read: " + result.stderr.strip()})
            except InterruptedError:
                raise
            except OSError as exc:
                warnings.append({"path": str(source_path), "kind": "attribute",
                                 "error": "getfacl not available: " + str(exc)})

        for name in sorted(names):
            if name in {"system.posix_acl_access", "system.posix_acl_default"}:
                continue
            try:
                value = os.getxattr(source_path, name, follow_symlinks=False)
                text_value = value.decode("utf-8")
                if "\x00" in text_value:
                    raise UnicodeDecodeError("utf-8", value, 0, len(value), "null byte")
                member.pax_headers["SCHILY.xattr." + name] = text_value
            except UnicodeDecodeError:
                warnings.append({"path": str(source_path), "kind": "attribute",
                                 "error": f"Binary attribute not kept ({name})."})
            except InterruptedError:
                raise
            except OSError as exc:
                warnings.append({"path": str(source_path), "kind": "attribute",
                                 "error": f"Attribute {name} could not be read: {exc}"})
        return member

    return apply


def flush_to_disk(fd):
    """Write a file on the disk itself. False when its file system cannot do it (some network shares).

    A disk that is full or failing only says so here: that error must reach the caller.
    """
    try:
        os.fsync(fd)
        return True
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS, errno.EROFS):
            return False
        raise


def sparse_extents(source, opened=None):
    """Return (logical size, data extents) for a genuinely sparse regular file.

    opened: descriptor of the file being copied, so that its map is never read from another file
    that took its name meanwhile.
    """
    source = Path(source)
    st = source.stat() if opened is None else os.fstat(opened)
    logical_size = st.st_size
    allocated = getattr(st, "st_blocks", 0) * 512
    if logical_size <= 0 or allocated >= logical_size * 0.90:
        return None
    if not hasattr(os, "SEEK_DATA") or not hasattr(os, "SEEK_HOLE"):
        return None
    fd = os.open(source, os.O_RDONLY) if opened is None else os.dup(opened)
    extents = []
    try:
        position = 0
        while position < logical_size:
            try:
                data = os.lseek(fd, position, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                if exc.errno in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
                    return None
                raise
            hole = os.lseek(fd, data, os.SEEK_HOLE)
            end = min(hole, logical_size)
            if end <= data:
                return None
            extents.append((data, end - data))
            position = end
    finally:
        os.close(fd)
    if sum(length for _, length in extents) >= logical_size * 0.90:
        return None
    return logical_size, extents


class PaddedReader:
    """Deliver exactly the announced number of bytes, whatever the source does.

    A log can be truncated, or a disk block can be unreadable, after the header
    was written. Like GNU tar, the missing part is filled with zeros so that
    the following members stay aligned; the caller then reports the file as
    incomplete. Only this file is affected, never the rest of the archive.
    """
    def __init__(self, stream, size, extents=None, prefix=b""):
        self.stream = stream
        self.prefix = memoryview(prefix)
        self.extents = [(0, size)] if extents is None else list(extents)
        self.extent_index = 0
        self.extent_offset = 0
        self.remaining = len(prefix) + sum(length for _, length in self.extents)
        self.missing = 0
        self.error = ""

    def _source(self, offset, length):
        try:
            self.stream.seek(offset)
            chunk = self.stream.read(length)
        except InterruptedError:
            raise
        except OSError as exc:
            self.error = str(exc)
            chunk = b""
        if len(chunk) < length:
            self.missing += length - len(chunk)
            chunk += b"\0" * (length - len(chunk))
        return chunk

    def read(self, size=-1):
        _raise_if_signalled()
        if size is None or size < 0:
            size = self.remaining
        output = bytearray()
        if len(self.prefix):
            output.extend(self.prefix[:size])
            self.prefix = self.prefix[size:]
        while len(output) < size and self.extent_index < len(self.extents):
            offset, length = self.extents[self.extent_index]
            take = min(size - len(output), length - self.extent_offset)
            if take > 0:
                output.extend(self._source(offset + self.extent_offset, take))
                self.extent_offset += take
            if self.extent_offset >= length:
                self.extent_index += 1
                self.extent_offset = 0
        self.remaining -= len(output)
        return bytes(output)


def _absent(path, exc):
    """Warning for an entry that is not in the archive at all. cause: the reason, for the program."""
    if isinstance(exc, FileNotFoundError):
        cause, reason = "vanished", "disappeared during the copy"
    elif isinstance(exc, PermissionError):
        cause, reason = "denied", "reading refused"
    elif getattr(exc, "errno", None) == errno.ENAMETOOLONG:
        cause, reason = "name", "path too long"
    else:
        cause = "io" if getattr(exc, "errno", None) in READ_ERRORS else "other"
        reason = "cannot be read: " + str(exc)
    return {"path": str(path), "kind": "absent", "cause": cause, "error": "Not copied, " + reason}


# The disk, or the share, did not give the data back: never a harmless remark.
READ_ERRORS = {errno.EIO, errno.EREMOTEIO, errno.EBADMSG, errno.EUCLEAN, errno.ENXIO, errno.ENODEV,
               errno.ESTALE, errno.ENOTCONN, errno.ETIMEDOUT}


def _stability(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _sparse_header(info, archive_name, logical_size, extents):
    """Turn a regular header into GNU sparse 1.0; return the extent map to write first."""
    # The map is stored in whole TAR blocks before the concatenated physical
    # extents. A zero-length terminal extent marks the trailing hole, as GNU tar does.
    entries = list(extents) + [(logical_size, 0)]
    text = (str(len(entries)) + "\n" +
            "".join(f"{offset}\n{length}\n" for offset, length in entries)).encode("ascii")
    prefix = text + b"\0" * (-len(text) % 512)
    info.pax_headers["GNU.sparse.major"] = "1"
    info.pax_headers["GNU.sparse.minor"] = "0"
    info.pax_headers["GNU.sparse.name"] = archive_name
    info.pax_headers["GNU.sparse.realsize"] = str(logical_size)
    info.size = len(prefix) + sum(length for _, length in extents)
    return prefix


def _contained_link(info, source, warnings):
    """Rewrite a relative link that would climb out of the archive.

    `../../../../etc/x` stops at / on a running system, but would leave the
    extraction folder on the new computer, where the package check refuses it.
    The absolute target says the same thing without ambiguity.
    """
    target = info.linkname
    if target.startswith("/"):
        return
    inside = posixpath.normpath(posixpath.join(posixpath.dirname(info.name), target))
    if inside not in (".", "..") and not inside.startswith("../"):
        return
    absolute = os.path.normpath(os.path.join(os.path.dirname(str(source)), target))
    info.linkname = absolute
    warnings.append({"path": str(source), "kind": "link",
                     "error": f"Relative link that leaves the package converted to an absolute link: {target} -> {absolute}"})


def add_path(tf, source, archive_name, warnings):
    """Add one path, using GNU sparse 1.0 when a regular file contains holes."""
    source, archive_name = Path(source), str(archive_name)
    before = source.lstat()
    if stat.S_ISSOCK(before.st_mode) or stat.S_ISCHR(before.st_mode) or stat.S_ISBLK(before.st_mode):
        warnings.append({
            "path": str(source), "kind": "special",
            "error": "Unix socket or special device not archived: it is not a data file that can be restored."
        })
        return False
    known_inodes = getattr(tf, "inodes", {})
    identity = (before.st_ino, before.st_dev)
    seen_before = identity in known_inodes
    info = tf.gettarinfo(str(source), arcname=archive_name)
    if info is None:
        warnings.append({"path": str(source), "kind": "special", "error": "File type that cannot be archived, ignored."})
        return False
    stream, written = None, False
    try:
        if info.isreg():
            # Opened before the header is written: a refusal stays a simple warning. Not blocking:
            # a pipe that took the name of the file meanwhile would wait for a writer for ever.
            stream = os.fdopen(os.open(
                source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK), "rb")
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError(errno.EAGAIN, "the file was replaced by something else during the copy")
        info = metadata_filter(source, warnings)(info)
        if info is None:
            return False
        if info.issym():
            _contained_link(info, source, warnings)
        reader = None
        if stream is not None:
            # A second name of an inode already archived is a hard link without
            # body: only the first name can carry a sparse map.
            sparse = sparse_extents(source, stream.fileno())
            if sparse is not None:
                logical_size, extents = sparse
                prefix = _sparse_header(info, archive_name, logical_size, extents)
                reader = PaddedReader(stream, logical_size, extents, prefix)
            else:
                reader = PaddedReader(stream, info.size)
        _write_member(tf, source, lambda: tf.addfile(info, reader))
        written = True
    finally:
        if stream is not None:
            stream.close()
        if not written and not seen_before:
            # Otherwise the next hard link would point to a member that is absent.
            known_inodes.pop(identity, None)
    if reader is None:
        return True
    if reader.missing:
        detail = f" ({reader.error})" if reader.error else ": file shortened during the copy"
        warnings.append({
            "path": str(source), "kind": "incomplete", "cause": "io" if reader.error else "shortened",
            "error": f"Incomplete content{detail}; {reader.missing} missing bytes replaced by zeros.",
        })
        return True
    try:
        if _stability(before) != _stability(source.lstat()):
            warnings.append({
                "path": str(source), "kind": "changed",
                "error": "File changed while it was archived; the consistency of its content is not guaranteed."
            })
    except InterruptedError:
        raise
    except OSError as exc:
        warnings.append({"path": str(source), "kind": "changed",
                         "error": "The stability of the file cannot be checked after the archive: " + str(exc)})
    return True


def _count_file(stats, size):
    stats["files"] += 1
    stats["bytes"] += size
    if stats["files"] % 2500 == 0:
        _emit(f"PROGRESS|{stats['files']}|{stats['bytes']}")


def add_tree(tf, source, archive_name, warnings, stats, policy=None):
    """Archive one root. What policy leaves out is listed in stats["exclusions"]."""
    source = Path(source)
    policy = policy or ExclusionPolicy("")
    exclusions = stats.setdefault("exclusions", [])

    def left_out(path, archived_as, directory):
        """Record and skip forbidden or regenerable entries."""
        if policy.forbidden(path) or policy.forbidden("/" + str(archived_as)):
            exclusions.append([str(path), "secret or identity specific to the source machine"])
            return True
        reason = policy.reason(path) if directory else policy.file_reason(path)
        if reason:
            exclusions.append([str(path), reason])
            return True
        return False

    try:
        if policy.forbidden(source) or policy.forbidden("/" + str(archive_name)):
            exclusions.append([str(source), "secret or identity specific to the source machine"])
            return
        # A symlink supplied as a backup root is a requested data root, not just
        # a shortcut. Resolve only the root itself; symlinks found inside a tree
        # remain preserved as links to avoid following arbitrary external paths.
        if source.is_symlink():
            source = source.resolve(strict=True)
        if not add_path(tf, source, archive_name, warnings):
            return
        stats["items"] += 1
        root_stat = os.stat(source)
    except (ArchiveStreamAborted, InterruptedError):
        raise
    except (OSError, RuntimeError, tarfile.TarError) as exc:
        warnings.append(_absent(source, exc))
        return
    if not stat.S_ISDIR(root_stat.st_mode):
        if stat.S_ISREG(root_stat.st_mode):
            _count_file(stats, root_stat.st_size)
        return
    root_device = root_stat.st_dev

    def onerror(exc):
        # Directory listing errors happen before any member is written: the
        # TAR stream stays aligned, so they remain warnings. Signals do not.
        if isinstance(exc, InterruptedError):
            raise exc
        warnings.append(_absent(getattr(exc, "filename", None) or source, exc))

    for base, dirs, files in os.walk(source, followlinks=False, onerror=onerror):
        parent = Path(base)
        archive_parent = Path(archive_name) / parent.relative_to(source)
        retained_dirs = []
        for name in dirs + files:
            _raise_if_signalled()
            item = parent / name
            arcname = str(archive_parent / name)
            try:
                item_stat = os.stat(item, follow_symlinks=False)
                directory = stat.S_ISDIR(item_stat.st_mode)
                if left_out(item, arcname, directory):
                    continue
                if item_stat.st_dev != root_device:
                    if directory and add_path(tf, item, arcname, warnings):
                        stats["items"] += 1
                    exclusions.append([str(item), "another file system mounted at this place"])
                    warnings.append({
                        "path": str(item), "kind": "mount",
                        "error": ("Mount point on another file system ignored; only its folder "
                                  "is kept, its content is not archived." if directory else
                                  "Entry located on a separately mounted file system; content ignored."),
                    })
                    continue
                if not add_path(tf, item, arcname, warnings):
                    continue
                stats["items"] += 1
                if directory:
                    retained_dirs.append(name)
                elif stat.S_ISREG(item_stat.st_mode):
                    _count_file(stats, item_stat.st_size)
            except (ArchiveStreamAborted, InterruptedError):
                raise
            except (OSError, RuntimeError, tarfile.TarError) as exc:
                warnings.append(_absent(item, exc))
        dirs[:] = retained_dirs


def add_document(tf, archive_name, text, uid, gid):
    """Add one generated text file to the archive."""
    payload = text.encode("utf-8", "backslashreplace")
    info = tarfile.TarInfo(archive_name)
    info.size, info.mode, info.mtime = len(payload), 0o644, int(time.time())
    info.uid, info.gid = uid, gid
    _write_member(tf, archive_name, lambda: tf.addfile(info, io.BytesIO(payload)))


def add_system_reference(tf, request, warnings, stats, owner_uid, owner_gid):
    """Copy the useful system configuration under migration/system-config/."""
    reference = system_collector.collect(
        str(request.get("user", "")), str(request.get("home", "")), str(request.get("root") or "/"))
    base = str(request.get("root") or "/").rstrip("/")
    kept = []
    for item in reference["items"]:
        _raise_if_signalled()
        source = Path(base + item["path"])
        try:
            if add_path(tf, source, item["archive_path"], warnings):
                kept.append(item)
                stats["items"] += 1
                stats["files"] += 1
                stats["bytes"] += item["bytes"]
        except (ArchiveStreamAborted, InterruptedError):
            raise
        except (OSError, RuntimeError, tarfile.TarError) as exc:
            warnings.append(_absent(item["path"], exc))
    index = {
        "usage": ("Reference of the old system. Read, compare, then take over case by case; "
                  "never copy this folder as a whole to the new computer."),
        "categories": system_collector.CATEGORIES,
        "items": kept, "not_copied": reference["not_copied"], "unreadable": reference["unreadable"],
    }
    add_document(tf, system_collector.ARCHIVE_INDEX,
                 json.dumps(index, ensure_ascii=False, indent=2), owner_uid, owner_gid)
    return index


def open_directory_chain_no_symlinks(path):
    """Open an existing canonical directory without following symlinks in its path."""
    resolved=Path(path).resolve(strict=True)
    if not resolved.is_dir():
        raise RuntimeError(f"Invalid output directory: {resolved}")
    flags=os.O_RDONLY|getattr(os,"O_DIRECTORY",0)|getattr(os,"O_CLOEXEC",0)
    nofollow=getattr(os,"O_NOFOLLOW",0)
    fd=os.open("/",flags)
    try:
        for component in resolved.parts[1:]:
            next_fd=os.open(component,flags|nofollow,dir_fd=fd)
            os.close(fd)
            fd=next_fd
        return fd
    except Exception:
        os.close(fd)
        raise


def mount_info_for_path(path):
    """Return the most specific mount containing path from Linux mountinfo."""
    target=Path(path).resolve(strict=True)
    best=None
    with open("/proc/self/mountinfo", "r", encoding="utf-8") as stream:
        for line in stream:
            before, separator, after=line.rstrip("\n").partition(" - ")
            if not separator:
                continue
            left=before.split()
            right=after.split()
            if len(left) < 6 or len(right) < 3:
                continue
            mount_text=left[4]
            for encoded, decoded in (("\\040", " "), ("\\011", "\t"),
                                     ("\\012", "\n"), ("\\134", "\\")):
                mount_text=mount_text.replace(encoded, decoded)
            mountpoint=Path(mount_text)
            if target != mountpoint and mountpoint not in target.parents:
                continue
            if best is None or len(mountpoint.parts) > len(best[0].parts):
                options=set(left[5].split(",")) | set(right[2].split(","))
                best=(mountpoint, right[0], options)
    return best


def root_owned_ntfs_output_directory(path, parent_fd, owner_uid, owner_gid):
    """Allow root-owned NTFS output directories only on explicitly root-mapped mounts.

    NTFS mounts commonly expose entries as root:root even when the logged-in
    user can write there. The exception is limited to NTFS drivers with explicit
    root ownership options, below (never at) the mountpoint, and directories
    that are root-owned and world-writable/searchable. Other filesystems keep
    the strict requester-ownership requirement.
    """
    try:
        info=os.fstat(parent_fd)
        if info.st_uid != 0 or info.st_gid != 0:
            return False
        required_mode=stat.S_IWOTH | stat.S_IXOTH
        if (info.st_mode & required_mode) != required_mode:
            return False
        target=Path(path).resolve(strict=True)
        mount=mount_info_for_path(target)
        if mount is None:
            return False
        mountpoint, fs_type, options=mount
        if target == mountpoint or mountpoint not in target.parents:
            return False
        if fs_type == "fuseblk":
            if not {"user_id=0", "group_id=0"}.issubset(options):
                return False
        elif fs_type == "ntfs3":
            if not {"uid=0", "gid=0"}.issubset(options):
                return False
        else:
            return False
        mount_fd=open_directory_chain_no_symlinks(mountpoint)
        try:
            mount_stat=os.fstat(mount_fd)
        finally:
            os.close(mount_fd)
        if mount_stat.st_uid != 0 or mount_stat.st_gid != 0:
            return False
        if mount_stat.st_dev != info.st_dev:
            return False
        if (mount_stat.st_mode & required_mode) != required_mode:
            return False
        named=os.stat(target, follow_symlinks=False)
        return (stat.S_ISDIR(named.st_mode) and
                named.st_dev == info.st_dev and named.st_ino == info.st_ino)
    except (OSError, RuntimeError, ValueError):
        return False


def verify_output_directory_owner(parent_fd, owner_uid, owner_gid, directory_path=None):
    info=os.fstat(parent_fd)
    if info.st_uid == owner_uid and info.st_gid == owner_gid:
        return
    if directory_path is not None and root_owned_ntfs_output_directory(
            directory_path, parent_fd, owner_uid, owner_gid):
        return
    raise RuntimeError(
        "The output folder does not belong to the requesting user; "
        "refused to write with root rights (exception limited to writable NTFS mounts)."
    )


def validate_output_path(path, owner_uid, owner_gid):
    raw=Path(path)
    if not raw.is_absolute():
        raw=Path.cwd()/raw
    if raw.name in {"",".",".."}:
        raise RuntimeError("Invalid output file name.")
    parent=raw.parent.resolve(strict=True)
    parent_fd=open_directory_chain_no_symlinks(parent)
    try:
        verify_output_directory_owner(parent_fd,owner_uid,owner_gid,parent)
        try:
            os.stat(raw.name,dir_fd=parent_fd,follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise RuntimeError(
                f"Output file already present or symbolic link refused: {raw.name}"
            )
    finally:
        os.close(parent_fd)
    return parent/raw.name


def create_output_file(path, owner_uid, owner_gid):
    parent_fd=open_directory_chain_no_symlinks(path.parent)
    try:
        verify_output_directory_owner(parent_fd,owner_uid,owner_gid,path.parent)
        flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0)
        return os.open(path.name,flags,0o600,dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def rewrite_output_file(path, content, owner_uid, owner_gid):
    parent_fd=open_directory_chain_no_symlinks(path.parent)
    try:
        verify_output_directory_owner(parent_fd,owner_uid,owner_gid,path.parent)
        flags=os.O_WRONLY|os.O_TRUNC|getattr(os,"O_NOFOLLOW",0)
        fd=os.open(path.name,flags,dir_fd=parent_fd)
        with os.fdopen(fd,"w",encoding="utf-8",errors="backslashreplace") as stream:
            stream.write(content)
    finally:
        os.close(parent_fd)


def unlink_output_file(path, owner_uid, owner_gid):
    parent_fd=open_directory_chain_no_symlinks(path.parent)
    try:
        verify_output_directory_owner(parent_fd,owner_uid,owner_gid,path.parent)
        try:
            os.unlink(path.name,dir_fd=parent_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(parent_fd)


def chown_output_file(path, owner_uid, owner_gid):
    parent_fd=open_directory_chain_no_symlinks(path.parent)
    try:
        verify_output_directory_owner(parent_fd,owner_uid,owner_gid,path.parent)
        fd=os.open(path.name,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0),dir_fd=parent_fd)
        try:
            os.fchown(fd,owner_uid,owner_gid)
            # The package holds keys and passwords: nobody but its owner reads it.
            os.fchmod(fd,0o600)
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def _compressor_failure(proc, interrupted):
    """Stop the compressor and return what it said before dying."""
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except OSError:
        pass
    if interrupted and proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait()
    message = ""
    if proc.stderr is not None:
        try:
            message = proc.stderr.read().decode("utf-8", "replace").strip()
            proc.stderr.close()
        except (OSError, ValueError):
            pass
    return message


def _explain_output_error(message, folder):
    """Say “destination full” instead of “Broken pipe”."""
    lowered = message.lower()
    full = "no space left" in lowered or "disk quota exceeded" in lowered or "quota" in lowered
    if not full:
        try:
            full = shutil.disk_usage(folder).free < 1024 * 1024
        except OSError:
            pass
    if full:
        return (f"Destination full: there is no space left in {folder}. "
                "The incomplete archive was deleted; free some space or choose another disk.")
    if "file too large" in lowered:
        return (f"The file system of {folder} refuses such a large file. "
                "The incomplete archive was deleted; choose a disk in exFAT, NTFS or ext4.")
    return ""


def create_archive(stage, roots, archive, warnings_file, owner_uid=None, owner_gid=None, compression="standard",
                   home=None, raw_roots=(), links=(), system_reference=None):
    """Write the archive. The optional arguments refine what is taken:

    home applies the exclusion policy to that home directory; raw_roots are
    copied without any exclusion; links are archived as links; system_reference
    ({"user", "home"}) adds the reference copy of the system configuration.
    """
    global _archive_running
    stage_input=Path(stage)
    try:
        stage_lstat=stage_input.lstat()
    except OSError as exc:
        raise RuntimeError(f"Staging directory not accessible: {exc}") from exc
    if stat.S_ISLNK(stage_lstat.st_mode) or not stat.S_ISDIR(stage_lstat.st_mode):
        raise RuntimeError("The staging directory cannot be a symbolic link.")
    stage=stage_input.resolve(strict=True)
    if owner_uid is None:
        owner_uid=stage_lstat.st_uid
    if owner_gid is None:
        owner_gid=stage_lstat.st_gid
    if stage_lstat.st_uid != owner_uid or stage_lstat.st_gid != owner_gid:
        raise RuntimeError("The owner of the staging directory is not the requesting user; privileged rights refused.")
    archive=validate_output_path(archive,owner_uid,owner_gid)
    warnings_file=validate_output_path(warnings_file,owner_uid,owner_gid)
    if archive.parent != warnings_file.parent:
        raise RuntimeError("The archive and COPY_WARNINGS.json must be in the same output folder.")
    if archive.name == warnings_file.name:
        raise RuntimeError("The archive and the warnings file must have different names.")
    roots = [str(x) for x in roots]
    if not stage.is_dir():
        raise RuntimeError("Staging directory missing.")
    if archive == stage or stage in archive.parents:
        raise RuntimeError("The archive cannot be created in the staging directory.")
    if not archive.parent.is_dir():
        raise RuntimeError("Destination of the archive missing.")

    warnings = []
    stats = {"items": 0, "files": 0, "bytes": 0, "exclusions": []}
    policy = ExclusionPolicy(home or "", raw_roots)
    reference = None
    commands = {
        "standard": ["/usr/bin/zstd", "-T4", "-3", "-q", "-c"],
        "high": ["/usr/bin/xz", "-T4", "-6", "-c"],
        "very_high": ["/usr/bin/xz", "-T1", "-9e", "-c"],
    }
    if compression not in commands:
        raise RuntimeError("Unknown compression profile.")
    archive_created=False
    warnings_created=False
    previous_signal_handlers={}
    _ABORT_SIGNALS.clear()
    def abort_on_signal(signum,frame):
        # Remember the signal: even if an InterruptedError were swallowed by a
        # library, the walk loop and the final check re-raise it.
        _ABORT_SIGNALS.append(signum)
        if _ABORT_REQUEST.is_set() and len(_ABORT_SIGNALS) > 1:
            return  # already aborting: do not interrupt the clean-up
        raise InterruptedError(f"Archive interrupted by the signal {signum}.")
    for signal_name in ("SIGTERM","SIGHUP","SIGINT"):
        signum=getattr(signal,signal_name,None)
        if signum is not None:
            try:
                previous_signal_handlers[signum]=signal.signal(signum,abort_on_signal)
            except ValueError:
                # signal.signal is only legal from the main thread; the privileged
                # helper itself is a dedicated process and normally runs there.
                pass
    with _ARCHIVE_STATE:
        _archive_running = True
    managed_signals={getattr(signal,name) for name in ("SIGTERM","SIGHUP","SIGINT")
                     if getattr(signal,name,None) is not None}
    old_signal_mask=signal.pthread_sigmask(signal.SIG_BLOCK,managed_signals)
    try:
        archive_fd=create_output_file(archive,owner_uid,owner_gid)
        archive_created=True
    finally:
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK,old_signal_mask)
        except BaseException:
            if archive_created:
                try:
                    unlink_output_file(archive,owner_uid,owner_gid)
                    archive_created=False
                except OSError:
                    pass
            raise
    with_archive_fd=archive_fd
    try:
        with os.fdopen(with_archive_fd,"wb") as archive_stream:
            proc = subprocess.Popen(commands[compression], stdin=subprocess.PIPE,
                                    stdout=archive_stream, stderr=subprocess.PIPE)
            try:
                with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tf:
                    # Stage contains a migration payload folder. Put that folder at the
                    # package root instead of nesting it as migration/migration.
                    payload = stage / "migration"
                    if not payload.is_dir():
                        raise RuntimeError("Migration content directory missing from the staging directory.")
                    add_tree(tf, payload, "migration", warnings, stats)
                    for raw in roots:
                        source = Path(raw)
                        try:
                            os.lstat(source)
                        except (FileNotFoundError, NotADirectoryError):
                            warnings.append({
                                "path": str(source), "kind": "absent", "cause": "vanished",
                                "error": "Backup root missing at the time of the archive; data not included."
                            })
                            continue
                        except OSError as exc:
                            # An encrypted folder that even root may not open, a disk error: named, and
                            # the rest of the package is still made.
                            _raise_if_signalled()
                            warnings.append(_absent(source, exc))
                            continue
                        add_tree(tf, source, str(source).lstrip("/"), warnings, stats, policy)
                        _raise_if_signalled()
                    for raw in links:
                        # The link itself; its content, when kept, is a root of its own.
                        link = Path(raw)
                        try:
                            if link.is_symlink() and add_path(tf, link, str(link).lstrip("/"), warnings):
                                stats["items"] += 1
                        except (ArchiveStreamAborted, InterruptedError):
                            raise
                        except (OSError, tarfile.TarError) as exc:
                            warnings.append(_absent(link, exc))
                    if system_reference:
                        reference = add_system_reference(
                            tf, system_reference, warnings, stats, owner_uid, owner_gid)
                    _raise_if_signalled()
                proc.stdin.close()
            except BaseException as exc:
                message = _compressor_failure(proc, isinstance(exc, InterruptedError))
                if isinstance(exc, (ArchiveStreamAborted, BrokenPipeError)):
                    explained = _explain_output_error(message, archive.parent)
                    if explained:
                        raise RuntimeError(explained) from exc
                    if message:
                        raise RuntimeError("Compression " + compression + " failed: " + message[-1000:]) from exc
                raise

            stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            if proc.stderr:
                proc.stderr.close()
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(_explain_output_error(stderr, archive.parent)
                                   or "Compression " + compression + " failed: " + stderr[-1000:])
            _raise_if_signalled()
            # Until here the end of the archive may only be in memory.
            _emit("FLUSHING|")
            try:
                flush_to_disk(archive_stream.fileno())
            except InterruptedError:
                raise
            except OSError as exc:
                raise RuntimeError(_explain_output_error(str(exc), archive.parent) or
                                   f"The destination disk could not save the archive: {exc}. "
                                   "It was deleted; check this disk or choose another one.") from exc
            _raise_if_signalled()

        old_signal_mask=signal.pthread_sigmask(signal.SIG_BLOCK,managed_signals)
        try:
            warnings_fd=create_output_file(warnings_file,owner_uid,owner_gid)
            warnings_created=True
        finally:
            try:
                signal.pthread_sigmask(signal.SIG_SETMASK,old_signal_mask)
            except BaseException:
                if warnings_created:
                    try:
                        unlink_output_file(warnings_file,owner_uid,owner_gid)
                        warnings_created=False
                    except OSError:
                        pass
                if archive_created:
                    try:
                        unlink_output_file(archive,owner_uid,owner_gid)
                        archive_created=False
                    except OSError:
                        pass
                raise
        with os.fdopen(warnings_fd,"w",encoding="utf-8",errors="backslashreplace") as stream:
            stream.write(json.dumps(warnings,ensure_ascii=False,indent=2))
        ownership_warnings = []
        if owner_uid is not None and owner_gid is not None:
            for target in (archive, warnings_file):
                try:
                    chown_output_file(target,owner_uid,owner_gid)
                except OSError as exc:
                    ownership_warnings.append({
                        "path": str(target), "kind": "attribute",
                        "error": "The owner cannot be changed on this file system: " + str(exc)
                    })
        if ownership_warnings:
            warnings.extend(ownership_warnings)
            rewrite_output_file(warnings_file,json.dumps(warnings,ensure_ascii=False,indent=2),owner_uid,owner_gid)
            if owner_uid is not None and owner_gid is not None:
                try:
                    chown_output_file(warnings_file,owner_uid,owner_gid)
                except OSError:
                    pass
        return {
            "archive": str(archive),
            "warnings": len(warnings),
            "files": stats["files"],
            "bytes": stats["bytes"],
            "incomplete": sum(1 for item in warnings if item.get("kind") == "incomplete"),
            "exclusions": stats["exclusions"],
            "system_reference": reference,
        }

    except BaseException:
        if warnings_created:
            try: unlink_output_file(warnings_file,owner_uid,owner_gid)
            except OSError: pass
        if archive_created:
            try: unlink_output_file(archive,owner_uid,owner_gid)
            except OSError: pass
        raise
    finally:
        with _ARCHIVE_STATE:
            _archive_running = False
        for signum,previous_handler in previous_signal_handlers.items():
            try:
                signal.signal(signum,previous_handler)
            except (OSError,ValueError):
                pass

_CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_OWN_FOLDER = re.compile(r"Mint-Migration-\d{8}-\d{6}(?:-\d+)?|mint-migration-stage-[A-Za-z0-9_]{8}")


def _remove_own_folder(raw, uid, gid):
    """Delete one unfinished package or preparation folder with the user's own rights."""
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or not _OWN_FOLDER.fullmatch(path.name):
        return False
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if os.geteuid() != 0 or uid == 0:
        shutil.rmtree(path, ignore_errors=True)
        return not path.exists()
    # Never as root: the child can only delete what the requester could delete.
    child = os.fork()
    if child == 0:
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            shutil.rmtree(path, ignore_errors=True)
        finally:
            os._exit(0)
    os.waitpid(child, 0)
    return not path.exists()


class GuardedSession:
    """Keep the promise “nothing is left behind” even if the window is killed.

    The window describes what it is about to do (folders created, containers
    stopped) and says DONE at the end. If it asks to cancel, or disappears,
    the archive stops, the containers are started again and the unfinished
    folders are removed from here.
    """
    def __init__(self, stream):
        self.stream = stream
        self.state = {"containers": [], "folders": []}
        self.owner = (0, 0)
        self.lines = None

    def update(self, guard):
        if isinstance(guard, dict):
            for key in self.state:
                values = guard.get(key)
                if isinstance(values, list):
                    self.state[key] = [str(item) for item in values]
            try:
                self.owner = (int(guard.get("owner_uid", self.owner[0])),
                              int(guard.get("owner_gid", self.owner[1])))
            except (TypeError, ValueError):
                pass

    def watch(self):
        """Read the window's messages in a thread while the archive is written."""
        import queue
        self.lines = queue.SimpleQueue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while True:
            try:
                line = self.stream.readline()
            except (OSError, ValueError):
                line = ""
            if not line or line.strip() == "CANCEL":
                self._abort()
            self.lines.put(line)
            if not line:
                return

    @staticmethod
    def _abort():
        """Wake the main thread, even inside a blocking write, until it has noticed.

        A signal that lands just before the blocking call starts does not
        interrupt it: it is sent again as long as the handler has not run.
        """
        while True:
            with _ARCHIVE_STATE:
                _ABORT_REQUEST.set()
                if not _archive_running or _ABORT_SIGNALS:
                    return
                os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.2)

    def next_line(self):
        return self.stream.readline() if self.lines is None else self.lines.get()

    def recover(self):
        """Start the stopped containers again, then remove the unfinished folders."""
        docker = shutil.which("docker")
        for name in self.state["containers"]:
            if docker and _CONTAINER_NAME.fullmatch(name):
                try:
                    subprocess.run([docker, "start", name], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=90, check=False)
                except (OSError, subprocess.SubprocessError):
                    pass
        # pkexec states who asked; the request itself is only a fallback.
        uid, gid = self.owner
        try:
            uid = int(os.environ["PKEXEC_UID"])
            gid = pwd.getpwuid(uid).pw_gid
        except (KeyError, ValueError):
            pass
        for raw in self.state["folders"]:
            _remove_own_folder(raw, uid, gid)
        self.state = {"containers": [], "folders": []}

    def finish(self):
        """Wait for DONE; anything else than an orderly end undoes the creation."""
        while True:
            line = self.next_line()
            text = line.strip()
            if text == "DONE":
                return
            if not line or text == "CANCEL":
                self.recover()
                return
            try:
                self.update(json.loads(text).get("guard"))
            except (ValueError, AttributeError):
                pass


def _archive_request(request):
    """Validate one session request and create its archive."""
    required=("stage","roots","archive","warnings","owner_uid","owner_gid","compression")
    if not isinstance(request,dict) or any(key not in request for key in required):
        raise RuntimeError("Incomplete privileged session request.")
    roots=request["roots"]
    if not isinstance(roots,list) or any(not isinstance(item,str) for item in roots):
        raise RuntimeError("Invalid list of archive roots.")
    # pkexec says who asked: the files are written for that account, whatever the request claims.
    asked_by=os.environ.get("PKEXEC_UID","")
    if asked_by.isdigit() and int(request["owner_uid"])!=int(asked_by):
        raise RuntimeError("The account of the request is not the one that gave the administrator authorisation.")
    compression=request["compression"]
    if compression not in ("standard","high","very_high"):
        raise RuntimeError("Unknown compression profile.")
    extra={}
    for key in ("raw_roots","links"):
        if request.get(key):
            if (not isinstance(request[key],list)
                    or any(not isinstance(item,str) for item in request[key])):
                raise RuntimeError("Invalid list of special paths.")
            extra[key]=request[key]
    if request.get("home"):
        extra["home"]=str(request["home"])
    if isinstance(request.get("system_reference"),dict):
        extra["system_reference"]={
            key:str(request["system_reference"].get(key,"")) for key in ("user","home")}
    return create_archive(
        request["stage"],roots,request["archive"],request["warnings"],
        int(request["owner_uid"]),int(request["owner_gid"]),compression,**extra
    )


def run_session():
    # A single authenticated PolicyKit process remains alive while the
    # unprivileged window prepares the package. The archive request is sent
    # later over this private stdin pipe, so no second password prompt or
    # expiring cached authorization is needed.
    if os.geteuid() != 0:
        raise RuntimeError("The privileged session did not get the root rights.")
    session=GuardedSession(sys.stdin)
    print("READY", flush=True)
    while True:
        line=session.next_line()
        text=line.strip()
        if not line or text=="CANCEL":
            session.recover()
            return 0
        if text=="DONE":
            return 0
        request=json.loads(text)
        if isinstance(request,dict) and "guard" in request:
            session.update(request["guard"])
            continue
        break
    guarded=isinstance(request,dict) and bool(request.get("guarded"))
    if not guarded:
        _emit("RESULT|"+json.dumps(_archive_request(request)))
        return 0
    session.watch()
    try:
        result=_archive_request(request)
    except Exception as exc:
        if _ABORT_REQUEST.is_set():
            session.recover()
            _emit("CANCELLED|")
        else:
            _emit("ERROR|"+json.dumps(str(exc)))
            session.finish()
        return 1
    _emit("RESULT|"+json.dumps(result))
    session.finish()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Archive helper of Mint Migration Manager")
    parser.add_argument("--session", action="store_true", required=True)
    parser.parse_args()
    return run_session()


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except Exception as exc:
        print(str(exc).encode("utf-8","backslashreplace").decode("utf-8"), file=sys.stderr)
        sys.exit(1)
