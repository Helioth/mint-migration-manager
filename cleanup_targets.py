"""Cleanup targets of this application: measure, then delete without ever leaving the target.

Each target is measured and cleaned with the same walk, which follows no link,
does not change disk, leaves the sockets, and goes on after an element that
resists. The size announced is the disk space really given back.
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

from exclusion_policy import vscode_obsolete_extensions

CHROMIUM_PROFILES = (
    # displayed name, data folder (open or not: open_applications says so, from the profile)
    ("Google Chrome", ".config/google-chrome"),
    ("Google Chrome", ".config/google-chrome-beta"),
    ("Google Chrome", ".config/google-chrome-unstable"),
    ("Google Chrome", ".var/app/com.google.Chrome/config/google-chrome"),
    ("Chromium", ".config/chromium"),
    ("Chromium", "snap/chromium/common/chromium"),
    ("Chromium", ".var/app/org.chromium.Chromium/config/chromium"),
)
VSCODE_NAMES = {"code", "code-insiders", "codium", "vscodium", "code-oss"}
VSCODE_SETTINGS = (".config/Code", ".config/Code - Insiders", ".config/VSCodium",
                   ".var/app/com.visualstudio.code/config/Code")
VSCODE_EXTENSIONS = (".vscode/extensions", ".vscode-insiders/extensions", ".vscode-oss/extensions")
VSCODE_CACHES = ("CachedExtensionVSIXs", "CachedData", "logs")
MMM_STATE = ".local/state/mint-migration-manager"
FLATPAK_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+){2,}$")


class Process(NamedTuple):
    pid: int
    uid: int
    names: frozenset
    places: tuple
    started: float | None = None  # start time (seconds since the epoch), None when unknown


def _boot_time():
    try:
        with open("/proc/stat", encoding="ascii", errors="replace") as source:
            for line in source:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _start_time(base, boot, ticks):
    """When the process started, from field 22 of /proc/PID/stat (the name may hold spaces and brackets)."""
    if boot is None:
        return None
    try:
        fields = Path(base, "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
        return boot + int(fields[19]) / ticks
    except (OSError, ValueError, IndexError):
        return None


def process_age(pid):
    """Seconds since the process started, from /proc/uptime: a change of the clock does not move it. None if
    unknown."""
    try:
        with open("/proc/uptime", encoding="ascii") as source:
            uptime = float(source.read().split()[0])
        fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(")", 1)[1].split()
        return uptime - int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def running_processes(details=False):
    """Snapshot of /proc. With details, also every path each process holds."""
    found = []
    own = os.getpid()
    boot, ticks = _boot_time(), os.sysconf("SC_CLK_TCK")
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) == own:
            continue
        base = f"/proc/{name}"
        try:
            uid = os.stat(base).st_uid
        except OSError:
            continue
        names, places = set(), []
        try:
            arguments = Path(base, "cmdline").read_bytes().split(b"\0")
        except OSError:
            arguments = []
        words = [os.fsdecode(item) for item in arguments if item]
        if words:
            names.add(os.path.basename(words[0].split(" ")[0]))
        links = ["exe"]
        if details:
            places += words
            links.append("cwd")
            try:
                links += ["fd/" + item for item in os.listdir(base + "/fd")]
            except OSError:
                pass
        for link in links:
            try:
                target = os.readlink(f"{base}/{link}").removesuffix(" (deleted)")
            except OSError:
                continue
            if link == "exe":
                names.add(os.path.basename(target))
            places.append(target)
        if details:
            try:
                text = Path(base, "maps").read_text(errors="replace")
                places += {line.split(None, 5)[5].strip() for line in text.splitlines() if "/" in line
                           and len(line.split(None, 5)) == 6}
            except (OSError, IndexError):
                pass
        found.append(Process(int(name), uid, frozenset(names), tuple(places), _start_time(base, boot, ticks)))
    return found


def in_use(path, processes):
    """True when any process runs from, works in, names or holds something below path."""
    text = str(path).rstrip("/")
    real = os.path.realpath(text)
    return any(text in place or real in place for item in processes for place in item.places)


class Outcome:
    def __init__(self):
        self.bytes = self.files = 0
        self.problems = []
        self._links = {}

    def account(self, info, deleting):
        """Count the disk space given back; a file with another name elsewhere gives none."""
        if stat.S_ISDIR(info.st_mode):
            return
        self.files += 1
        size = info.st_blocks * 512
        if info.st_nlink <= 1:
            self.bytes += size
        elif not deleting:
            seen = self._links.get((info.st_dev, info.st_ino), 0) + 1
            self._links[info.st_dev, info.st_ino] = seen
            if seen == info.st_nlink:
                self.bytes += size


class TargetRefused(OSError):
    pass


def chrome_guard(base, path):
    """Last barrier: inside a Chrome data folder only “CacheStorage” may be emptied."""
    relative = os.path.relpath(str(path), str(base))
    for name, folder in CHROMIUM_PROFILES:
        if name != "Google Chrome":
            continue
        if folder == relative or folder.startswith(relative + "/") or relative == ".":
            raise TargetRefused("this target contains the Google Chrome profile")
        if relative.startswith(folder + "/"):
            rest = relative[len(folder) + 1:].split("/")
            if len(rest) < 3 or rest[1:3] != ["Service Worker", "CacheStorage"]:
                raise TargetRefused("protected data of Google Chrome")


def sweep(base, path, keep_root, delete, older_than=None):
    """Measure, or delete, one target below base. Never raises for one odd entry.

    Every folder is opened from the previous one without following links, so a
    link put in the way after the analysis cannot lead outside the target.
    """
    outcome = Outcome()
    base = Path(base)
    chrome_guard(base, path)
    parts = Path(path).relative_to(base).parts
    if not parts or ".." in parts:
        raise TargetRefused("target outside the home folder refused")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    folder = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            try:
                inner = os.open(part, flags, dir_fd=folder)
            except FileNotFoundError:
                return outcome
            except OSError as exc:
                raise TargetRefused(f"symbolic link or unexpected folder in the path ({part})") from exc
            os.close(folder)
            folder = inner
        name = parts[-1]
        try:
            info = os.lstat(name, dir_fd=folder)
        except FileNotFoundError:
            return outcome
        if stat.S_ISLNK(info.st_mode):
            raise TargetRefused("the target is a symbolic link")
        if info.st_dev != os.fstat(folder).st_dev:
            raise TargetRefused("the target is on another disk")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise TargetRefused("the target is neither a file nor a folder")

        def note(shown, reason):
            outcome.problems.append((shown, reason))

        def visit(parent, entry, shown, remove_folder, depth):
            try:
                found = os.lstat(entry, dir_fd=parent)
                if stat.S_ISDIR(found.st_mode):
                    if found.st_dev != info.st_dev:
                        note(shown, "another disk is mounted here, left in place")
                        return
                    if older_than is not None and depth:
                        return
                    current = os.open(entry, flags, dir_fd=parent)
                    try:
                        with os.scandir(current) as listing:
                            names = [item.name for item in listing]
                        for child in names:
                            visit(current, child, f"{shown}/{child}", True, depth + 1)
                    finally:
                        os.close(current)
                    if remove_folder:
                        outcome.account(found, delete)
                        if delete:
                            os.rmdir(entry, dir_fd=parent)
                    return
                if stat.S_ISSOCK(found.st_mode) or not (stat.S_ISREG(found.st_mode) or stat.S_ISLNK(found.st_mode)):
                    note(shown, "socket or special file, left in place")
                    return
                if older_than is not None and (not stat.S_ISREG(found.st_mode) or found.st_mtime >= older_than):
                    return
                if delete:
                    os.unlink(entry, dir_fd=parent)
                outcome.account(found, delete)
            except FileNotFoundError:
                return
            except RecursionError:
                note(shown, "folders nested too deeply, left in place")
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:  # folder not empty: the reason is already noted further down
                    note(shown, exc.strerror or str(exc))

        visit(folder, name, str(path), not keep_root, 0)
    finally:
        os.close(folder)
    return outcome


class Found:
    """What one target would remove now, or why it must wait."""

    def __init__(self, paths=(), blocked="", note="", older_than=None):
        self.paths = list(paths)  # (path, keep the folder itself)
        self.blocked, self.note, self.older_than = blocked, note, older_than


class Context:
    """State shared by the targets during one analysis or one cleaning."""

    def __init__(self, home=None, now=None):
        self.home = Path(home or Path.home()).resolve()
        self.now = float(time.time() if now is None else now)
        self._light = self._full = None

    @property
    def processes(self):
        if self._light is None:
            self._light = running_processes()
        return self._light

    @property
    def detailed_processes(self):
        if self._full is None:
            self._full = running_processes(details=True)
        return self._full

    def running(self, names):
        return any(item.names & set(names) for item in self.processes)

    def profile_in_use(self, folder):
        """A browser works in this data folder now: the same rule as before a package is created."""
        import open_applications  # it relies on this module, so it is loaded only here
        return open_applications.folder_in_use(folder, self.processes, home=self.home)


def _folder(relative):
    def find(context):
        path = context.home / relative
        return Found([(path, True)] if os.path.lexists(path) else [])
    return find


def _unused_folder(relative):
    def find(context):
        path = context.home / relative
        if not os.path.lexists(path):
            return Found()
        busy = in_use(path, context.detailed_processes)
        return Found([(path, True)], blocked="a program is using it right now" if busy else "")
    return find


def _qt_shaders(context):
    cache = context.home / ".cache"
    if cache.is_symlink():
        return Found([(cache / "qtshadercache-", True)])  # refused and reported by sweep()
    return Found([(path, True) for path in sorted(cache.glob("qtshadercache-*"))])


def _npm_logs(context):
    path = context.home / ".npm/_logs"
    return Found([(path, True)] if os.path.lexists(path) else [], older_than=context.now - 30 * 86400)


def _npx(context):
    base = context.home / ".npm/_npx"
    if base.is_symlink() or not base.is_dir():
        return Found([(base, True)] if base.is_symlink() else [])
    free, used = [], []
    for path in sorted(base.iterdir()):
        (used if in_use(path, context.detailed_processes) else free).append((path, False))
    if used and not free:
        return Found(used, blocked="npx tool(s) in use")
    return Found(free, note=f"{len(used)} tool(s) in use, kept" if used else "")


def _cache_storage(product):
    def find(context):
        paths, blocked = [], ""
        for name, relative in CHROMIUM_PROFILES:
            if name != product:
                continue
            base = context.home / relative
            for profile in sorted(base.glob("*/Preferences")):
                target = profile.parent / "Service Worker" / "CacheStorage"
                if target.is_symlink() or not target.is_dir():
                    continue
                if context.profile_in_use(base):
                    blocked = f"{product} is open: close it, then run the analysis again"
                paths.append((target, True))
        return Found(paths, blocked)
    return find


def _vscode_closed(context, paths):
    busy = paths and context.running(VSCODE_NAMES)
    return Found(paths, "VS Code is open: close it, then run the analysis again" if busy else "")


def _vscode_extensions(context):
    paths = [(context.home / relative / name, False)
             for relative in VSCODE_EXTENSIONS
             for name in vscode_obsolete_extensions(context.home / relative)]
    return _vscode_closed(context, paths)


def _vscode_caches(context):
    paths = [(context.home / relative / name, True) for relative in VSCODE_SETTINGS for name in VSCODE_CACHES
             if os.path.isdir(context.home / relative / name)]
    return _vscode_closed(context, paths)


def _old_inventories(context):
    base = context.home / MMM_STATE
    return Found([(path, False) for path in sorted(base.glob("inventory.sqlite3.invalid-*"))])


def _flatpak_data(context):
    base = context.home / ".var/app"
    try:
        names = sorted(item.name for item in base.iterdir() if item.is_dir() and not item.is_symlink())
    except OSError:
        return Found()
    if not names:
        return Found()
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return Found(blocked="Flatpak was not found: it is impossible to know what is installed")
    try:
        done = subprocess.run([flatpak, "list", "--app", "--columns=application"], capture_output=True,
                              text=True, errors="replace", timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        done = None
    if done is None or done.returncode:
        return Found(blocked="the list of the Flatpak applications cannot be read")
    installed = {line.strip() for line in done.stdout.splitlines()}
    paths = [(base / name, False) for name in names if FLATPAK_ID.match(name) and name not in installed
             and not in_use(base / name, context.detailed_processes)]
    return Found(paths, note="contains their settings and their data: " + ", ".join(
        path.name for path, _keep in paths) if paths else "")


class Target(NamedTuple):
    identity: str
    label: str
    find: object
    ticked: bool = True
    detail: str = ""


TARGETS = (
    Target("mesa", "Mesa shader cache", _folder(".cache/mesa_shader_cache")),
    Target("qt-shaders", "Qt shader cache", _qt_shaders),
    Target("npm-cache", "npm cache (_cacache)", _unused_folder(".npm/_cacache")),
    Target("npm-logs", "Old npm logs (> 30 days)", _npm_logs),
    Target("npx", "Downloaded npx tools (.npm/_npx)", _npx, detail="npx downloads them again when needed"),
    Target("paddlex", "Temporary files of PaddleX", _unused_folder(".paddlex/temp")),
    Target("chrome-cachestorage", "Google Chrome: offline copies of web sites", _cache_storage("Google Chrome"),
           detail="only Service Worker/CacheStorage; passwords, cookies and sessions are not touched"),
    Target("chromium-cachestorage", "Chromium: offline copies of web sites", _cache_storage("Chromium"),
           detail="only Service Worker/CacheStorage"),
    Target("vscode-extensions", "VS Code: old versions of extensions", _vscode_extensions,
           detail="versions that VS Code itself marked as obsolete"),
    Target("vscode-caches", "VS Code: installers, cached code and logs", _vscode_caches),
    Target("mmm-inventories", "Old inventories of this application", _old_inventories),
    Target("flatpak-data", "Data of removed Flatpaks", _flatpak_data, ticked=False),
)


def examine(target, context, delete=False, only=None):
    """Measure or clean one target. Returns bytes, files, paths, blocked, note, problems, error.

    A target used by an open application is measured, but never cleaned.

    only restricts a cleaning to the paths shown by the analysis.
    """
    result = {"bytes": 0, "files": 0, "paths": [], "blocked": "", "note": "", "problems": [], "error": ""}
    try:
        found = target.find(context)
    except OSError as exc:
        result["error"] = exc.strerror or str(exc)
        return result
    result["blocked"], result["note"] = found.blocked, found.note
    if found.blocked and delete:
        return result
    for path, keep_root in found.paths:
        if only is not None and str(path) not in only:
            continue
        try:
            outcome = sweep(context.home, path, keep_root, delete, found.older_than)
        except OSError as exc:
            result["error"] = f"{path.name}: {exc.strerror or exc}"
            continue
        result["bytes"] += outcome.bytes
        result["files"] += outcome.files
        result["problems"] += outcome.problems
        if outcome.files or not delete:
            result["paths"].append(str(path))
    return result
