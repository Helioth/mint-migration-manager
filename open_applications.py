"""Browsers and mail clients open while their profile is copied.

Their databases (cookies, saved passwords, sessions, history, messages) change
while they run: a copy made at that moment can arrive broken, and the program
then throws it away on the new computer. Creation asks to close them first, and
the result names the files that changed during the copy anyway.

"Open" is decided from the profile itself, not from a program name: a program
called "chrome" may be a headless copy (Puppeteer, Playwright, an Electron
application) working in its own temporary profile.
- Chrome and the browsers built on Chromium hold SingletonLock in their data
  folder, a link to "host-pid": open when that pid, on this computer, is a
  browser of the same kind run by this account.
- Firefox, LibreWolf and Thunderbird hold "lock" (a link to "address:+pid")
  and .parentlock (a lock the system lists in /proc/locks) in their profile.
- A command line may also name a profile elsewhere (--user-data-dir, --profile):
  it counts when that profile is in the package.
Evolution, Geary and GNOME Web hold no such lock: their program name decides.
"""
from __future__ import annotations

import glob
import os
import socket
from pathlib import Path
from typing import NamedTuple

import cleanup_targets


class Application(NamedTuple):
    label: str
    names: frozenset      # process names, as /proc gives them
    folders: tuple        # profile folders, relative to the home
    locks: tuple = ()     # the lock of each profile in use, relative to the home (with *)


def _chromium(*folders):
    return tuple(f"{folder}/SingletonLock" for folder in folders)


def _mozilla(*folders):
    return tuple(f"{folder}/*/{name}" for folder in folders for name in ("lock", ".parentlock"))


APPLICATIONS = (
    Application("Google Chrome", frozenset({"chrome", "google-chrome", "google-chrome-stable",
                                            "google-chrome-beta", "google-chrome-unstable"}),
                (".config/google-chrome", ".config/google-chrome-beta", ".config/google-chrome-unstable",
                 ".var/app/com.google.Chrome"),
                _chromium(".config/google-chrome", ".config/google-chrome-beta", ".config/google-chrome-unstable",
                          ".var/app/com.google.Chrome/config/google-chrome*")),
    Application("Chromium", frozenset({"chromium", "chromium-browser"}),
                (".config/chromium", "snap/chromium", ".var/app/org.chromium.Chromium"),
                _chromium(".config/chromium", "snap/chromium/common/chromium",
                          ".var/app/org.chromium.Chromium/config/chromium")),
    Application("Brave", frozenset({"brave", "brave-browser"}),
                (".config/BraveSoftware", ".var/app/com.brave.Browser"),
                _chromium(".config/BraveSoftware/*", ".var/app/com.brave.Browser/config/BraveSoftware/*")),
    Application("Microsoft Edge", frozenset({"msedge", "microsoft-edge", "microsoft-edge-stable"}),
                (".config/microsoft-edge", ".var/app/com.microsoft.Edge"),
                _chromium(".config/microsoft-edge*", ".var/app/com.microsoft.Edge/config/microsoft-edge*")),
    Application("Vivaldi", frozenset({"vivaldi", "vivaldi-bin"}), (".config/vivaldi",),
                _chromium(".config/vivaldi")),
    Application("Opera", frozenset({"opera"}), (".config/opera",), _chromium(".config/opera")),
    Application("Firefox", frozenset({"firefox", "firefox-bin", "firefox-esr"}),
                (".mozilla/firefox", "snap/firefox", ".var/app/org.mozilla.firefox"),
                _mozilla(".mozilla/firefox", "snap/firefox/common/.mozilla/firefox",
                         ".var/app/org.mozilla.firefox/.mozilla/firefox")),
    Application("LibreWolf", frozenset({"librewolf"}), (".librewolf", ".var/app/io.gitlab.librewolf-community"),
                _mozilla(".librewolf", ".var/app/io.gitlab.librewolf-community/.librewolf")),
    Application("Thunderbird", frozenset({"thunderbird", "thunderbird-bin"}),
                (".thunderbird", "snap/thunderbird", ".var/app/org.mozilla.Thunderbird"),
                _mozilla(".thunderbird", "snap/thunderbird/common/.thunderbird",
                         ".var/app/org.mozilla.Thunderbird/.thunderbird")),
    Application("Evolution", frozenset({"evolution"}),
                (".local/share/evolution", ".config/evolution", ".var/app/org.gnome.Evolution")),
    Application("Geary", frozenset({"geary"}), (".local/share/geary", ".var/app/org.gnome.Geary")),
    Application("GNOME Web", frozenset({"epiphany"}), (".local/share/epiphany", ".var/app/org.gnome.Epiphany")),
)
# Chromium-based browsers often name their main program "chrome": the path tells them apart.
_CHROME_LIKE = (("chromium", "Chromium"), ("brave", "Brave"), ("msedge", "Microsoft Edge"),
                ("vivaldi", "Vivaldi"), ("/opera", "Opera"))
_BY_LABEL = {application.label: application for application in APPLICATIONS}
CHROMIUM_FAMILY = frozenset({"Google Chrome", "Chromium", "Brave", "Microsoft Edge", "Vivaldi", "Opera"})
MOZILLA_FAMILY = frozenset({"Firefox", "LibreWolf", "Thunderbird"})


def identify(process):
    """The application a process belongs to, or None."""
    for application in APPLICATIONS:
        if process.names & application.names:
            if application.label == "Google Chrome":
                where = " ".join(process.places).lower()
                for marker, label in _CHROME_LIKE:
                    if marker in where:
                        return _BY_LABEL[label]
            return application
    return None


def _selected(folder, inventory, options):
    """True when the package would take something inside this folder."""
    if inventory is None:
        return True
    active = {key for key, value in (options or {}).items() if value}
    prefix = folder.rstrip("/") + "/"
    return any((entry[0] == folder or str(entry[0]).startswith(prefix)) and set(entry[3]) & active
               for entry in inventory.get("entries", []))


def _inner_pids(pid):
    """The numbers a process has in the namespaces below ours (a Flatpak sandbox gives it its own)."""
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace") as status:
            for line in status:
                if line.startswith("NSpid:"):
                    return {int(number) for number in line.split()[2:] if number.isdigit()}
    except OSError:
        pass
    return set()


def _locked_inodes():
    """{inode: pids} of the locks the system lists (fcntl and flock)."""
    found = {}
    try:
        with open("/proc/locks", encoding="utf-8", errors="replace") as listing:
            for line in listing:
                fields = line.split()
                if "->" in fields:
                    continue  # a process waiting for the lock, not holding it
                if len(fields) >= 6 and fields[4].isdigit() and fields[5].count(":") == 2:
                    inode = fields[5].rsplit(":", 1)[1]
                    if inode.isdigit():
                        found.setdefault(int(inode), set()).add(int(fields[4]))
    except OSError:
        pass
    return found


def _lock_pids(lock, locks):
    """The pids a lock names: SingletonLock "host-pid" (this host only), lock "address:+pid", .parentlock held."""
    name = os.path.basename(lock)
    if name == ".parentlock":
        try:
            return locks.get(os.stat(lock).st_ino, set())
        except OSError:
            return set()
    try:
        target = os.readlink(lock)
    except OSError:
        return set()
    if name == "SingletonLock":
        host, _, pid = target.rpartition("-")
        return {int(pid)} if pid.isdigit() and host == socket.gethostname() else set()
    pid = target.rpartition(":")[2].lstrip("+")
    return {int(pid)} if pid.isdigit() else set()


LOCK_MARGIN_SECONDS = 60     # between a browser's start and the lock it makes
STARTING_SECONDS = 60        # a browser this young may not have opened its profile files yet


def _files_inside(pid, folder):
    """True when this process holds a file open inside the folder (/proc/PID/fd), None when that cannot be
    read (another sandbox, a process that is not dumpable)."""
    base = folder.rstrip("/") + "/"
    try:
        names = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return None
    for name in names:
        try:
            if os.readlink(f"/proc/{pid}/fd/{name}").startswith(base):
                return True
        except OSError:
            continue
    return False


def _profile_files_held(folder, family, browsers):
    """True when a browser process of this family holds a file in the profile; None when none could be read."""
    folder, answers = os.path.realpath(folder), set()
    for process, application in browsers:
        if application.label in family:
            answer = _files_inside(process.pid, folder)
            if answer:
                return True
            answers.add(answer)
    return False if False in answers else None


def _held(pids, family, browsers, since=None, folder=None):
    """True when one of these pids is a live browser of this family, run by this account, holding the profile.

    folder: the profile folder of the lock; a browser that names another profile
    on its command line does not hold this one. since: when the lock was made
    (None for a .parentlock: the system itself names its holder). The open
    files decide first: a browser of this family that holds a file in the
    profile holds it, whatever the clock says. Otherwise the dates must agree
    (started at most a minute after the lock), and, when the open files can be
    read, the browser must still be starting: an older browser that holds no
    file there got the pid of a crashed one. The age comes from /proc/uptime, so
    setting the clock forward or back changes nothing.
    """
    for process, application in browsers:
        if application.label not in family or (process.pid not in pids and not pids & _inner_pids(process.pid)):
            continue
        named = _profile_arguments(process, application) if folder else []
        if named and os.path.realpath(folder) not in {os.path.realpath(path) for path in named}:
            continue
        if since is None or folder is None:
            return True
        files = _profile_files_held(folder, family, browsers)
        if files:
            return True
        dates = process.started is None or process.started <= since + LOCK_MARGIN_SECONDS
        if files is None:
            if dates:
                return True
            continue
        age = cleanup_targets.process_age(process.pid)
        if dates and age is not None and age < STARTING_SECONDS:
            return True
    return False


def _made(lock):
    """When a lock link was made (a held .parentlock needs no date: the system names its holder)."""
    if os.path.basename(lock) == ".parentlock":
        return None
    try:
        return os.lstat(lock).st_mtime
    except OSError:
        return None


def _profile_arguments(process, application):
    """Profile folders named on the command line (--user-data-dir, --profile), made absolute."""
    try:
        with open(f"/proc/{process.pid}/cmdline", "rb") as source:
            words = [os.fsdecode(word) for word in source.read().split(b"\0") if word]
    except OSError:
        return []
    if len(words) == 1:
        words = words[0].split(" ")  # a renderer rewrites its command line as one string
    found = []
    for index, word in enumerate(words):
        if application.label in CHROMIUM_FAMILY and word.startswith("--user-data-dir="):
            found.append(word.split("=", 1)[1])
        elif application.label in MOZILLA_FAMILY:
            if word in ("-profile", "--profile") and index + 1 < len(words):
                found.append(words[index + 1])
            elif word.startswith(("-profile=", "--profile=")):
                found.append(word.split("=", 1)[1])
    try:
        cwd = os.readlink(f"/proc/{process.pid}/cwd")
    except OSError:
        cwd = "/"
    # As Chrome and Firefox do: a "~" left by the shell is a folder name, not the home.
    return [os.path.normpath(os.path.join(cwd, folder)) for folder in found if folder]


def _browsers(processes, uid):
    return [(process, application) for process in processes if process.uid == uid
            for application in [identify(process)] if application is not None]


def open_profiles(home=None, processes=None, uid=None):
    """[(label, folder)] of the browser and mail profiles in use now, by this account."""
    home = Path(home or Path.home())
    uid = os.getuid() if uid is None else uid
    processes = cleanup_targets.running_processes() if processes is None else processes
    browsers = _browsers(processes, uid)
    found, locks = [], None
    base = glob.escape(str(home))
    for application in APPLICATIONS:
        if application.locks:
            family = CHROMIUM_FAMILY if application.label in CHROMIUM_FAMILY else MOZILLA_FAMILY
            for pattern in application.locks:
                for lock in sorted(glob.glob(f"{base}/{pattern}")):
                    if lock.endswith("/.parentlock") and locks is None:
                        locks = _locked_inodes()
                    if _held(_lock_pids(lock, locks or {}), family, browsers, _made(lock), os.path.dirname(lock)):
                        found.append((application.label, os.path.dirname(lock)))
        elif any(found_application is application for _process, found_application in browsers):
            found += [(application.label, str(home / folder)) for folder in application.folders
                      if (home / folder).exists()]
    for process, application in browsers:
        if application.label in CHROMIUM_FAMILY | MOZILLA_FAMILY:
            for folder in _profile_arguments(process, application):
                real = os.path.realpath(folder)  # a profile reached through a link is the same profile
                found.append((owner(real, os.path.realpath(home)) or owner(folder, home)
                              or f"{application.label} (profile {_shown(folder, home)})", folder))
    unique, seen = [], set()
    for label, folder in found:
        real = os.path.realpath(folder)
        if real not in seen:
            seen.add(real)
            unique.append((label, folder))
    return unique


def _shown(folder, home):
    inside = str(home).rstrip("/") + "/"
    return "~/" + folder[len(inside):] if folder.startswith(inside) else folder


def owner(path, home=None):
    """The application whose profile folders hold this path, or None."""
    home = str(Path(home or Path.home()))
    for application in APPLICATIONS:
        for folder in application.folders:
            root = f"{home}/{folder}"
            if path == root or path.startswith(root + "/"):
                return application.label
    return None


def running(home=None, inventory=None, options=None, processes=None, uid=None):
    """Labels of the browsers and mail clients open now whose profile is in the selection.

    A profile outside the home (a headless browser's temporary folder) is never in the package.
    """
    home = Path(home or Path.home())
    inside = str(home).rstrip("/") + "/"
    found = []
    for label, folder in open_profiles(home, processes, uid):
        if label not in found and folder.startswith(inside) and _selected(folder, inventory, options):
            found.append(label)
    return found


def folder_in_use(folder, processes=None, uid=None, home=None):
    """True when a browser uses this data folder now (the cleanup's own check, same rules)."""
    folder = os.path.realpath(str(folder))
    for _label, used in open_profiles(home, processes, uid):
        used = os.path.realpath(used)
        if used == folder or used.startswith(folder + "/") or folder.startswith(used + "/"):
            return True
    return False


def changed_profile_files(warnings, home=None, limit=12):
    """[{application, files}] for the browser and mail files that changed while they were copied.

    Only names are given, relative to the profile folder, never contents.
    """
    home = str(Path(home or Path.home()))
    found = {}
    for warning in warnings:
        if warning.get("kind") not in ("changed", "incomplete"):
            continue
        path = str(warning.get("path", ""))
        for application in APPLICATIONS:
            for folder in application.folders:
                root = f"{home}/{folder}/"
                if path.startswith(root):
                    found.setdefault(application.label, []).append(path[len(root):])
                    warning["application"] = application.label
                    break
            if warning.get("application"):
                break
    return [{"application": label, "files": names[:limit], "count": len(names)}
            for label, names in found.items()]


def describe(changes):
    """One French line per application, for the result and the activity log."""
    lines = []
    for change in changes:
        more = change["count"] - len(change["files"])
        names = ", ".join(change["files"]) + (f" and {more} more" if more > 0 else "")
        lines.append(f"• {change['application']}: {names}")
    return lines
