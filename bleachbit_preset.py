#!/usr/bin/python3
"""Reads the choices saved in BleachBit, and protects Google Chrome.

MMM never changes these choices. Before a preset is started, it checks that no
ticked box erases the passwords, cookies, sessions or site data of Google Chrome.
An unreadable or unexpected file counts as “not checked” and is not started. The
same module serves for the profile of the user and, in the administrator helper,
for the profile of root.
"""
from __future__ import annotations

import configparser
import fnmatch
import functools
import gettext
import glob
import hashlib
import itertools
import os
import pwd
import re
import stat
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import NamedTuple

SYSTEM_CLEANERS = "/usr/share/bleachbit/cleaners"
PRESET_FILE = ".config/bleachbit/bleachbit.ini"
PERSONAL_CLEANERS = ".config/bleachbit/cleaners"
MAX_PRESET_BYTES = 8 * 1024 * 1024
WILDCARD = re.compile(r"[*?\[]")
GLOB_SEARCHES = {"glob", "walk.all", "walk.files", "walk.top"}  # BleachBit expands these with glob.iglob

CHROME = "google_chrome"
# BleachBit box: name shown in its window.
CHROME_PROTECTED_OPTIONS = {
    "cookies": "Cookies", "passwords": "Passwords", "session": "Session",
    "site_data": "Site data", "sync": "Sync",
}
CHROME_EXCLUSION_ARGUMENTS = (
    "--except", ",".join(f"{CHROME}.{option}" for option in CHROME_PROTECTED_OPTIONS))
CHROME_FOLDERS = (
    ".config/google-chrome", ".config/google-chrome-beta", ".config/google-chrome-unstable",
    ".config/google-chrome-canary",
    ".var/app/com.google.Chrome/config/google-chrome",
    ".var/app/com.google.ChromeDev/config/google-chrome",
)
# What must never disappear from a Chrome profile. The names of internal files
# serve to recognise a deep scan that is too wide.
CHROME_PROTECTED_ENTRIES = (
    "Cookies", "Cookies-journal", "Network/Cookies", "Network/Cookies-journal",
    "Extension Cookies", "Safe Browsing Cookies",
    "Login Data", "Login Data-journal", "Login Data For Account", "Login Data For Account-journal",
    "Current Session", "Current Tabs", "Last Session", "Last Tabs",
    "Sessions/Session_13300000000000000", "Sessions/Tabs_13300000000000000",
    "Session Storage/000003.log", "Session Storage/CURRENT",
    "Local Storage/leveldb/000003.log", "Local Storage/leveldb/000005.ldb",
    "Local Storage/leveldb/MANIFEST-000001", "Local Storage/leveldb/CURRENT", "Local Storage/leveldb/LOCK",
    "IndexedDB/https_example.org_0.indexeddb.leveldb/000003.log",
    "IndexedDB/https_example.org_0.indexeddb.blob/1/00/1",
    "WebStorage/1/IndexedDB/indexeddb.leveldb/000003.log", "WebStorage/QuotaManager",
    "databases/Databases.db", "File System/Origins/000003.log",
    "Sync Data/LevelDB/000003.log", "Sync Data Backup/LevelDB/000003.log",
    "Service Worker/Database/000003.log",
)
CHROME_PROTECTED_JSON = {"profile", "account_info", "google_services", "sync"}
FALSE_VALUES = {"0", "no", "false", "off", "f"}
TRUE_VALUES = {"1", "yes", "true", "on", "t"}
SENSITIVE_OPTIONS = {"passwords": "passwords", "cookies": "cookies", "session": "sessions",
                     "site_data": "site data"}


def cli_arguments(preview=False):
    """Command-line arguments for the saved preset, without Chrome's protected options."""
    return ["--preview" if preview else "--clean", "--preset", *CHROME_EXCLUSION_ARGUMENTS]


class Preset:
    """The boxes ticked in one BleachBit profile; problem tells why it cannot be trusted."""

    def __init__(self, path):
        self.path = str(path)
        self.ticks = set()
        self.unclear = set()
        self.custom_paths = []
        self.digest = ""
        self.problem = ""
        self.language = ""  # a language forced in BleachBit's own preferences, "" when it follows the system

    @property
    def readable(self):
        return not self.problem


def read_preset(home):
    """Read the preset with the rules BleachBit itself applies."""
    preset = Preset(Path(home) / PRESET_FILE)
    try:
        info = os.stat(preset.path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PRESET_BYTES:
            preset.problem = "the options file of BleachBit is not a normal file"
            return preset
        data = Path(preset.path).read_bytes()
    except FileNotFoundError:
        preset.problem = ("no choice is saved in BleachBit for this account: open BleachBit, "
                          "tick what you want, then close it")
        return preset
    except OSError as exc:
        preset.problem = f"the options file of BleachBit is unreadable ({exc.strerror or exc})"
        return preset
    preset.digest = hashlib.sha256(data).hexdigest()
    parser = configparser.RawConfigParser(delimiters=("=",))
    parser.optionxform = str
    try:
        parser.read_string(data.decode("utf-8-sig", errors="surrogateescape"))
    except (configparser.Error, ValueError):
        preset.problem = "the options file of BleachBit has an unexpected format"
        return preset
    if not parser.has_section("tree"):
        preset.problem = "the options file of BleachBit contains no saved box"
        return preset
    if parser.has_section("bleachbit"):
        automatic = str(parser.get("bleachbit", "auto_detect_lang", fallback="True")).strip().lower()
        forced = str(parser.get("bleachbit", "forced_language", fallback="")).strip()
        if automatic not in TRUE_VALUES and forced:
            preset.language = forced
    for key, value in parser.items("tree"):
        text = str(value or "").strip().lower()
        if text in TRUE_VALUES:
            preset.ticks.add(key)
        elif text not in FALSE_VALUES:
            preset.unclear.add(key)
    if parser.has_section("custom/paths"):
        preset.custom_paths = [value.strip() for key, value in parser.items("custom/paths")
                               if key.endswith("_path") and value.strip()]
    return preset


class Cleaner:
    def __init__(self, identity, label, personal):
        self.identity, self.label, self.personal = identity, label, personal
        self.running, self.variables, self.options = [], {}, {}


_LINUX = {"linux", "unix"}
_OTHER_SYSTEMS = {"bsd", "darwin", "freebsd", "macos", "netbsd", "openbsd", "windows"}


def _for_linux(element):
    """Whether BleachBit 6 uses this element on Linux (its General.os_match); in doubt, yes.

    os may be a list such as "linux,windows" or "!windows". Only an element
    that names other systems alone, or rules Linux out, is left aside.
    """
    tokens = [token.strip() for token in element.get("os", "").split(",") if token.strip()]
    negative = {token[1:].strip() for token in tokens if token.startswith("!")}
    positive = {token for token in tokens if not token.startswith("!")}
    if negative & _LINUX:
        return False
    return not positive or not positive <= _OTHER_SYSTEMS


def load_cleaners(home, system_folder=SYSTEM_CLEANERS):
    """Definitions of the cleaners, those shipped with BleachBit and the personal ones."""
    found = {}
    for folder, personal in ((Path(system_folder), False), (Path(home) / PERSONAL_CLEANERS, True)):
        try:  # BleachBit takes any name ending in .xml, whatever its case
            files = sorted(path for path in folder.iterdir() if path.name.lower().endswith(".xml"))
        except OSError:
            continue
        for path in files:
            try:
                root = ET.parse(path).getroot()
            except (OSError, ET.ParseError, ValueError):
                continue
            if root.tag != "cleaner" or not root.get("id"):
                continue
            cleaner = Cleaner(root.get("id"), (root.findtext("label") or root.get("id")).strip(), personal)
            for item in root.findall("running"):
                if _for_linux(item) and item.text:
                    cleaner.running.append((item.get("type", ""), item.text.strip(),
                                            item.get("same_user", "false") == "true"))
            for item in root.findall("var"):
                cleaner.variables[item.get("name", "")] = [
                    (value.text or "").strip() for value in item.findall("value")
                    if _for_linux(value) and value.text]
            for option in root.findall("option"):
                cleaner.options[option.get("id", "")] = (
                    (option.findtext("label") or option.get("id", "")).strip(),
                    [dict(action.attrib) for action in option.findall("action") if _for_linux(action)])
            found.setdefault(cleaner.identity, []).append(cleaner)
    return found


# The fallbacks BleachBit itself sets at start-up when they are missing (Bootstrap.py).
XDG_DEFAULTS = (("XDG_CONFIG_HOME", ".config"), ("XDG_CACHE_HOME", ".cache"), ("XDG_DATA_HOME", ".local/share"))
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _variables(home, environ=None):
    """The environment BleachBit will see: its own, HOME and the XDG folders filled in."""
    values = dict(os.environ if environ is None else environ)
    values["HOME"] = str(home)
    for name, default in XDG_DEFAULTS:
        if not values.get(name):
            values[name] = f"{home}/{default}"
    if not values.get("USER"):
        try:
            values["USER"] = next(entry.pw_name for entry in pwd.getpwall() if entry.pw_dir == str(home))
        except (StopIteration, OSError):
            pass
    return values


def _expand(path, home, environ=None):
    """Expand a path as BleachBit does (environment variables, then ~ and ~account)."""
    values = _variables(home, environ)
    path = _VARIABLE.sub(lambda match: values.get(match.group(1) or match.group(2), match.group(0)), path)
    if path == "~" or path.startswith("~/"):
        return str(home) + path[1:]
    if path.startswith("~"):
        name, separator, rest = path[1:].partition("/")
        try:
            return pwd.getpwnam(name).pw_dir + separator + rest
        except (KeyError, ValueError):
            return path
    return path


def _paths_of(cleaner, action, home, environ=None):
    """Every path of one action, its $$variables$$ replaced by each of their values.

    The paths stay as BleachBit gives them to the system: a ".." is only
    resolved later, after the link before it (see _physical).
    """
    paths = [action.get("path", "")]
    for name, values in cleaner.variables.items():
        marker = f"$${name}$$"
        paths = [path.replace(marker, value) for path in paths for value in (values if marker in path else [""])]
    return [_expand(path, home, environ) for path in paths if path]


def every_home():
    """Homes a path written in a cleaner could reach: root and the people's accounts."""
    try:
        entries = pwd.getpwall()
    except OSError:
        entries = []
    return sorted({entry.pw_dir for entry in entries
                   if (entry.pw_uid == 0 or 1000 <= entry.pw_uid < 60000) and entry.pw_dir.startswith("/")})


def _unknown_reaches(path, protected):
    """A variable left unexpanded: could its unknown value lead to a protected file?

    BleachBit keeps such a variable as plain text, so this only matters if its
    environment were not the one expected. The part after it is compared with
    every tail of every protected path; an empty part (the variable alone) may
    reach anything.
    """
    tail = re.sub(r"^\{?[A-Za-z_][A-Za-z0-9_]*\}?", "", path.rsplit("$", 1)[1])
    parts = [part for part in tail.split("/") if part]
    if not parts:
        return True
    if not tail.startswith("/"):
        parts[0] = "*" + parts[0]  # the value may end with the start of a name
    for item in protected:
        names = [part for part in item.split("/") if part]
        for start in range(len(names) - len(parts) + 1):
            if all(fnmatch.fnmatchcase(b, a) or fnmatch.fnmatchcase(a, b) for a, b in zip(parts, names[start:])):
                return True
    return False


def _physical(path, follow_last=True):
    """Where the system leads `path` today: each link resolved before the ".." after it.

    Deleting a link removes the link, so its target only counts when the last
    name is followed (a folder BleachBit walks into).
    """
    head, name = os.path.split(path)
    if follow_last or name in ("", ".", ".."):
        return os.path.realpath(path)
    return os.path.join(os.path.realpath(head or "."), name)


def _resolved(path, cache, follow_last=True):
    """The path written, and the same path with the links of its fixed part resolved."""
    key = (path, follow_last)
    if key not in cache:
        fixed = WILDCARD.split(path, maxsplit=1)[0]
        if fixed == path:
            real = _physical(path, follow_last)
        else:
            head, _, _ = fixed.rpartition("/")
            real = os.path.realpath(head or "/") + path[len(head):] if head else path
        cache[key] = tuple(dict.fromkeys((os.path.normpath(path), real)))
    return cache[key]


def _glob_places(pattern, follow_last, chrome, cache):
    """Where BleachBit's glob leads today, near Chrome only.

    Same function as BleachBit (glob.iglob), so links after a * and a ".."
    after them lead where they would lead during the cleaning. The folders
    that the start of the pattern finds are kept with the last name as a
    pattern: a protected file created later in such a folder still counts.
    """
    key = ("glob", pattern, follow_last)
    if key not in cache:
        # A match the system reaches as written is already covered by the pattern itself.
        places = [place for match in glob.iglob(pattern)
                  for place in [_physical(match, follow_last)] if place != os.path.normpath(match)]
        head, name = os.path.split(pattern)
        if WILDCARD.search(head) and name not in ("", ".", ".."):
            places += [os.path.join(real, name) for folder in glob.iglob(head) if os.path.isdir(folder)
                       for real in [os.path.realpath(folder)] if real != os.path.normpath(folder)]
        cache[key] = tuple(dict.fromkeys(place for place in places if _may_concern(place, chrome)))
    return cache[key]


def chrome_profiles(folder):
    """Profile folders of one Chrome data folder, with the usual names in any case."""
    names = {"Default", "Profile 1"}
    try:
        with os.scandir(folder) as listing:
            names.update(item.name for item in listing
                         if item.is_dir(follow_symlinks=False)
                         and os.path.lexists(os.path.join(item.path, "Preferences")))
    except OSError:
        pass
    return sorted(names)


def chrome_folders(homes, environ=None, home=None):
    """Chrome data folders of every home, as written and with their links resolved.

    The account whose environment is given may have moved its configuration
    folder with XDG_CONFIG_HOME: Chrome follows it, so the check does too.
    """
    folders = [f"{account}/{folder}" for account in homes for folder in CHROME_FOLDERS]
    if home is not None:
        config = _variables(home, environ)["XDG_CONFIG_HOME"].rstrip("/")
        folders += [config + folder[len(".config"):] for folder in CHROME_FOLDERS if folder.startswith(".config/")]
    folders = [os.path.normpath(folder) for folder in folders]
    return list(dict.fromkeys(folders + [os.path.realpath(folder) for folder in folders]))


def protected_chrome_paths(home, folders=None):
    """Concrete paths that no cleaning may touch."""
    folders = folders or [f"{home}/{folder}" for folder in CHROME_FOLDERS]
    return [f"{folder}/{profile}/{entry}"
            for folder in folders for profile in chrome_profiles(folder)
            for entry in CHROME_PROTECTED_ENTRIES]


def _may_concern(pattern, folders):
    """Cheap test: the part before any * is above or below one of these folders."""
    fixed = WILDCARD.split(pattern, maxsplit=1)[0]
    return any(folder.startswith(fixed) or fixed.startswith(folder) for folder in folders)


@functools.lru_cache(maxsize=65536)
def _parts(path):
    return tuple(part for part in path.split("/") if part)


def _pattern_reaches(pattern, protected):
    """True when deleting `pattern` (with * and ?) would remove `protected` or a part of it."""
    left, right = _parts(pattern), _parts(protected)
    return bool(left) and all(a == b or fnmatch.fnmatchcase(b, a) or fnmatch.fnmatchcase(a, b)
                              for a, b in zip(left, right))


def _action_touches_chrome(cleaner, action, home, protected, chrome, environ=None, cache=None, cwd=None):
    """True when the action may remove a protected Chrome file; "?" when that cannot be known.

    cwd is the folder BleachBit is started in: a relative path is taken from
    there, as BleachBit does. "command" marks an external command, whose
    effect no path tells.
    """
    command = action.get("command", "")
    if command == "sqlite.vacuum":
        return False  # reorganises the file without removing any data
    if command == "process":
        return "command"
    cache = {} if cache is None else cache
    cwd = str(home) if cwd is None else str(cwd)
    written = _paths_of(cleaner, action, home, environ)
    absolute = [os.path.join(cwd, path) for path in written]
    # A variable BleachBit could not expand here is a doubt, if it may lead into Chrome.
    for path in map(os.path.normpath, written):
        if "$" in path and _may_concern(path.split("$", 1)[0] + "*", chrome) and _unknown_reaches(path, protected):
            return "?"
    search = action.get("search", "")
    # BleachBit walks into the folder found, link or not (os.walk follows its top).
    follow = search.startswith("walk.") or search == "deep"
    paths = list(dict.fromkeys(item for path in absolute for item in _resolved(path, cache, follow)))
    if search in GLOB_SEARCHES:
        paths += [place for path in absolute if WILDCARD.search(path)
                  for place in _glob_places(path, follow, chrome, cache) if place not in paths]
    if command == "json":
        return (any(path.startswith(chrome) for path in paths)
                and action.get("address", "") in CHROME_PROTECTED_JSON)
    if search == "deep":
        # Each top as BleachBit names it (relative or not), and where it really leads.
        tops = [(name, real) for path, full in (zip(written, absolute) if written else [(str(home), str(home))])
                for name in dict.fromkeys((os.path.normpath(path), os.path.normpath(full)))
                for real in _resolved(full, cache, True)]

        def seen_as(path):
            """The protected path as BleachBit's walk would name it, under each top."""
            for written_top, real_top in tops:
                for top in (real_top, written_top):
                    if path == top or path.startswith(top.rstrip("/") + "/"):
                        yield written_top + path[len(top):]
                        yield path

        def matches(path):
            # No regex: every file below the top, except those nregex or nwholeregex keep.
            try:
                if action.get("regex") and not re.search(action["regex"], os.path.basename(path)):
                    return False
                if action.get("nregex") and re.search(action["nregex"], os.path.basename(path)):
                    return False
                if action.get("wholeregex") and not re.search(action["wholeregex"], path):
                    return False
                if action.get("nwholeregex") and re.search(action["nwholeregex"], path):
                    return False
            except re.error:
                return True
            return True
        return any(matches(name) for path in protected for name in seen_as(path))
    return any(_pattern_reaches(path, item) for path in paths if _may_concern(path, chrome) for item in protected)


def chrome_objections(preset, home, cleaners=None, homes=None, environ=None, cwd=None):
    """Boxes that would erase Chrome's secrets: nothing must run while there are any.

    Each entry is a name as BleachBit shows it. Chrome is looked for in
    every home a path could reach (homes, by default every account and root),
    under its written and its real path. environ is the environment BleachBit
    receives; cwd is the folder it is started in (by default the home), for
    the relative paths.
    """
    home = str(home)
    cwd = home if cwd is None else str(cwd)
    cleaners = load_cleaners(home) if cleaners is None else cleaners
    homes = list(dict.fromkeys([home] + [str(item) for item in (every_home() if homes is None else homes)]))
    chrome = tuple(chrome_folders(homes, environ, home))
    objections = []
    for option, label in CHROME_PROTECTED_OPTIONS.items():
        if f"{CHROME}.{option}" in preset.ticks | preset.unclear:
            objections.append(f"Google Chrome → {label}")
    protected = protected_chrome_paths(home, chrome)
    cache = {}
    for tick in sorted(preset.ticks):
        identity, _, option = tick.partition(".")
        if identity == CHROME and option in CHROME_PROTECTED_OPTIONS:
            continue
        for cleaner in cleaners.get(identity, []):
            label, actions = cleaner.options.get(option, ("", []))
            answers = [_action_touches_chrome(cleaner, action, home, protected, chrome, environ, cache, cwd)
                       for action in actions]
            if any(answers):
                kind = "personal cleaner " if cleaner.personal else ""
                doubt = ("" if True in answers else
                         " (external command, impossible to check)" if "command" in answers else
                         " (path impossible to check)")
                objections.append(f"{kind}{cleaner.label} → {label}{doubt}")
    if "system.custom" in preset.ticks | preset.unclear:
        for path in preset.custom_paths:
            absolute = os.path.join(cwd, _expand(path, home, environ))
            places = set(_resolved(absolute, cache))
            absolute = os.path.normpath(absolute)
            if "$" in absolute and _may_concern(absolute.split("$", 1)[0] + "*", chrome) \
                    and _unknown_reaches(absolute, protected):
                places.add("/")
            if any(place == folder or place.startswith(folder + "/") or folder.startswith(place.rstrip("/") + "/")
                   for place in places for folder in chrome):
                objections.append(f"System → Custom: the path {path}")
    return list(dict.fromkeys(objections))


# BleachBit's preview is read in English: MMM starts it with LC_ALL=C, which it
# follows unless a language is forced in its own preferences. The format of the
# preview decides (en_GB prints the same lines); this only explains a preview
# that could not be read.
def language_problem(preset, administrator=False):
    """Explanation, when a language is forced in BleachBit, for a preview MMM could not read."""
    if not preset.language:
        return ""
    where = "BleachBit started as administrator" if administrator else "BleachBit"
    return (f"BleachBit is set to a fixed language ({preset.language}): MMM can only read its preview "
            f"in English, nothing was started. In {where}, Preferences menu, “Languages” tab, tick "
            "“Auto-detect language”, then run the analysis again. Its window then follows "
            "the language of the system.")


# The boxes and the preview are checked against BleachBit 6: older versions
# erase more in Chrome (4.6: “Cache” takes Service Worker and File System,
# “History” takes Session Storage) and run the commands of personal cleaners.
# 5.0.2, the version of Linux Mint 27, still erases these three, and refuses
# --except (added in 5.1.0).
MINIMUM_VERSION = (6, 0)
# Said wherever BleachBit is missing or too old. The packages of the distributions
# are not enough: 4.6.0 in Linux Mint 22, 5.0.2 in Linux Mint 27. An AppImage has
# neither /usr/bin/bleachbit, the only program the administrator line starts, nor
# SYSTEM_CLEANERS, where MMM reads the names of what is about to be erased.
INSTALL_ADVICE = (
    "Install BleachBit 6 from the site of its publisher (https://www.bleachbit.org/download/linux): take the .deb "
    "package made for your system, not the AppImage. If Linux Mint 27 is not in the list, take the package for "
    "Ubuntu 26.04. The repositories of Linux Mint 22 and 27 only have an older version. Then run the analysis again.")
_VERSION = re.compile(r"BleachBit version (\d+)\.(\d+)((?:\.\d+)*)")


def version_problem(output, administrator=False):
    """Explanation when `bleachbit --version` names a version older than 6; "" otherwise."""
    found = _VERSION.search(str(output or ""))
    if not found or (int(found[1]), int(found[2])) >= MINIMUM_VERSION:
        return ""
    version = f"{found[1]}.{found[2]}{found[3]}"
    line = "the administrator line" if administrator else "this line"
    return (f"BleachBit {version} is installed: MMM checks your boxes and reads the preview of BleachBit 6, "
            f"nothing was started for {line}. An older version can erase more in Google Chrome. "
            + INSTALL_ADVICE)


def verify(preset, home, cleaners=None, homes=None, environ=None, cwd=None):
    """(can it run, explanation when it cannot).

    cwd: the folder BleachBit is started in (by default the home).
    """
    if not preset.readable:
        return False, "BleachBit settings not checked: " + preset.problem + "."
    if not preset.ticks:
        return False, "No box is ticked in BleachBit for this account: nothing to clean."
    objections = chrome_objections(preset, home, cleaners, homes, environ, cwd)
    if objections:
        return False, ("Line not started, to protect Google Chrome. In BleachBit, untick: "
                       + "; ".join(objections) + ". Then run the analysis again.")
    return True, ""


# ---------------------------------------------------------------- BleachBit's own preview
# The decisive check: what BleachBit itself lists, in `bleachbit --preview --preset`
# run by the same account just before. The rules above stay as a first filter.
# Every line must be understood: a file line (label, size, path, the path
# taken from the folder BleachBit was started in when it is relative; BleachBit
# prints "label size " with an empty path for its own operations), a line of the
# final summary, or a known message. Any other line is a doubt.
PREVIEW_ENTRY = re.compile(r"(?P<label>.+?) (?P<size>(?:\?|-?\d+(?:[.,]\d+)?(?:[kKMGTPE]i?)?)B) (?P<path>.*)")
PREVIEW_COMPLETE = re.compile(r"^Disk space to be recovered: ", re.MULTILINE)
PREVIEW_SUMMARY = re.compile(r"Disk space to be recovered: .*|Files to be deleted: \d+|Special operations: \d+"
                             r"|Errors: \d+")
PREVIEW_EXTERNAL = "Run external command: "  # a personal cleaner's command: what it erases cannot be known
# Printed before wiping the free space (system.free_disk_space): text only, no file.
PREVIEW_NOTES_6 = {
    "Wiping empty space removes traces of files that were deleted without shredding, but it will not free "
    "additional disk space. The process can take a very long time and may temporarily slow your computer. It is "
    "not necessary if your drive is protected with full-disk encryption. The method works best on traditional "
    "hard drives. On solid-state drives, it is less reliable, and frequent use contributes to wear.",
    "To stop this process, press the abort button on the toolbar and wait.",
    "If the application is force closed before the process is complete, large files may remain on the disk, and "
    "they may use all available space. To remove them, start BleachBit again.",
}
PREVIEW_NOTES_46 = {
    "Wiping free disk space erases remnants of files that were deleted without shredding. It does not free up space.",
}
PREVIEW_NOTES = PREVIEW_NOTES_6 | PREVIEW_NOTES_46
PREVIEW_HARMLESS = {"Vacuum", "Skip"}    # Vacuum rewrites a database and removes nothing; Skip: kept by the keep list
PREVIEW_NO_FOLLOW = {"Delete", "Truncate"}  # BleachBit never follows the last link of these
# A protected file, or anything inside a protected folder, of any Chrome profile.
CHROME_PROTECTED_ROOTS = (
    "Cookies", "Cookies-journal", "Network/Cookies", "Network/Cookies-journal",
    "Extension Cookies", "Extension Cookies-journal", "Safe Browsing Cookies", "Safe Browsing Cookies-journal",
    "Login Data", "Login Data-journal", "Login Data For Account", "Login Data For Account-journal",
    "Current Session", "Current Tabs", "Last Session", "Last Tabs", "Sessions", "Session Storage",
    "Local Storage", "IndexedDB", "WebStorage", "databases", "File System", "Sync Data", "Sync Data Backup",
    "Service Worker/Database",
)


def _name_goes_on(path, cache):
    """True when the last name of `path` is the start of a real name holding a line break."""
    folder, name = os.path.split(path)
    if folder not in cache:
        try:
            with os.scandir(folder or "/") as listing:
                cache[folder] = [item.name for item in listing if "\n" in item.name]
        except OSError:
            cache[folder] = []
    return any(other.startswith(name + "\n") for other in cache[folder])


class _Doubt(NamedTuple):
    line: str
    after: str  # the file printed just before, when there is one


def _scan(output, cwd):
    """(entries, doubts) of a BleachBit preview; see preview_lines."""
    lines, names = str(output or "").split("\n"), {}
    entries, doubts = [], []
    index, previous = 0, ""
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line.strip() or PREVIEW_SUMMARY.fullmatch(line) or line in PREVIEW_NOTES:
            previous = ""
            continue
        match = None if line.startswith(PREVIEW_EXTERNAL) else PREVIEW_ENTRY.fullmatch(line)
        if not match:
            doubts.append(_Doubt(line, previous))
            previous = ""
            continue
        if not match["path"]:
            previous = ""
            continue  # an operation of BleachBit itself (apt-get clean, clipboard…): no file
        label, path = match["label"], os.path.join(cwd, match["path"])
        entries.append((label, path))
        while index < len(lines) and _name_goes_on(path, names):
            following = PREVIEW_ENTRY.fullmatch(lines[index])
            if following and following["path"]:  # read both ways
                entries.append((following["label"], os.path.join(cwd, following["path"])))
            path += "\n" + lines[index]
            index += 1
            entries.append((label, path))
        previous = path
    return entries, doubts


def preview_lines(output, cwd):
    """(entries, doubts) of a BleachBit preview.

    The preview is split on line feeds only: a carriage return, a tab or a byte
    that is not UTF-8 stays inside its file name (the caller decodes the bytes
    with surrogateescape). entries: (label, absolute path) of each file line; a
    relative path is taken from cwd, the folder BleachBit was started in. A name
    holding a line feed is printed on two lines: it is put back together, from
    the real folder, and checked as well. doubts: the lines MMM cannot read.
    """
    entries, doubts = _scan(output, cwd)
    return entries, [doubt.line for doubt in doubts]


def quoted(text, home=None):
    """A path or a line, safe to show: “…”, control characters and undecodable bytes written out."""
    text = str(text)
    if home:
        prefix = str(home).rstrip("/") + "/"
        text = "~/" + text[len(prefix):] if text.startswith(prefix) else text
    shown = []
    for character in text:
        code = ord(character)
        if 0xDC80 <= code <= 0xDCFF:
            shown.append(f"\\x{code - 0xDC00:02x}")  # a byte that is not UTF-8 (surrogateescape)
        elif character in "\n\r\t":
            shown.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[character])
        elif code < 32 or code == 127 or 0xD800 <= code <= 0xDFFF:
            shown.append(f"\\x{code:02x}" if code < 256 else "?")
        else:
            shown.append(character)
    return "“" + "".join(shown) + "”"


def preview_entries(output, cwd="/"):
    """(label, path) of each file line of a BleachBit preview."""
    return iter(preview_lines(output, cwd)[0])


def _inside_chrome_secrets(place, folders, exists):
    """True when `place` is, lies inside or contains a protected entry of a Chrome profile."""
    for folder in folders:
        if place == folder or folder.startswith(place.rstrip("/") + "/"):
            if exists(folder):
                return True
            continue
        if not place.startswith(folder + "/"):
            continue
        profile, _, inner = place[len(folder) + 1:].partition("/")
        for root in CHROME_PROTECTED_ROOTS:
            if inner == root or inner.startswith(root + "/"):
                return True
            if (not inner or root.startswith(inner + "/")) and exists(os.path.join(folder, profile, root)):
                return True
    return False


LOCALE_FOLDER = "/usr/share/locale"


def action_names(language, localedir=None):
    """{label as BleachBit prints it in a forced language: its action}, for the actions MMM treats apart.

    Taken from BleachBit's own catalogue for that language (en_CA prints
    “Compact database” for Vacuum). A word that two messages share is left
    out: it is read as an unknown label, the most careful way. None when no
    language is forced or it has no catalogue: the labels are BleachBit's
    English ones.
    """
    if not language:
        return None
    path = gettext.find("bleachbit", localedir or LOCALE_FOLDER, [language])
    if not path:
        return None
    try:
        with open(path, "rb") as source:
            catalog = getattr(gettext.GNUTranslations(source), "_catalog", {})
    except (OSError, ValueError, UnicodeError, IndexError):
        return {}  # unreadable: every label is unknown
    printed = {}
    for message, text in catalog.items():
        if isinstance(message, str) and message and isinstance(text, str) and text:
            printed.setdefault(text, set()).add(message)
    names = {}
    for action in PREVIEW_HARMLESS | PREVIEW_NO_FOLLOW:
        word = catalog.get(action) or action
        if printed.get(word, set()) <= {action}:
            names[word] = action
    return names


def preview_review(output, home, homes=None, environ=None, cwd=None, forced=""):
    """(Chrome secrets BleachBit's own preview would erase, lines it cannot check); None when incomplete.

    cwd: the folder BleachBit was started in, by default the home. forced: the
    language forced in BleachBit's preferences; its labels are read back to
    BleachBit's actions (action_names), never guessed from the word.
    """
    if not PREVIEW_COMPLETE.search(str(output or "")):
        return None
    names = action_names(forced)
    folders = chrome_folders([str(home)] + every_home() if homes is None else homes, environ, home)
    folders = [folder.rstrip("/") for folder in folders]
    parents, known = {}, {}

    def physical(path):
        head, name = os.path.split(path)
        if head not in parents:
            parents[head] = os.path.realpath(head or "/")
        return os.path.join(parents[head], name) if name not in ("", ".", "..") else os.path.realpath(path)

    def exists(path):
        if path not in known:
            known[path] = os.path.lexists(path)
        return known[path]

    entries, doubts = _scan(output, str(home) if cwd is None else str(cwd))
    found = []
    for label, path in entries:
        action = label if names is None else names.get(label)
        if action in PREVIEW_HARMLESS:
            continue
        for real in [path, *_replaced_bytes(path, exists)]:
            places = {os.path.normpath(real), physical(real)}
            if action not in PREVIEW_NO_FOLLOW:
                places.add(os.path.realpath(real))  # a file opened and rewritten: its link is followed
            if any(_inside_chrome_secrets(place, folders, exists) for place in places):
                found.append(path)
                break
    return list(dict.fromkeys(found)), doubts


def _replaced_bytes(path, exists, limit=200):
    """BleachBit 6 prints each byte of a name that is not UTF-8 as “?”: the real paths it may stand for."""
    if "?" not in path or exists(path):
        return []
    pattern = glob.escape(path).replace("[?]", "?")
    # Python 3.10 lacks this option; nothing is lost there, a dot is never one of the replaced bytes.
    hidden = {"include_hidden": True} if sys.version_info >= (3, 11) else {}
    return list(itertools.islice(glob.iglob(pattern, **hidden), limit))


def preview_objections(output, home, homes=None, environ=None, cwd=None, forced=""):
    """Chrome secrets that BleachBit's own preview would erase, and the lines it cannot check; None when the
    preview is not complete."""
    review = preview_review(output, home, homes, environ, cwd, forced)
    return None if review is None else review[0] + [doubt.line for doubt in review[1]]


def _short(line):
    return line if len(line) <= 120 else line[:120] + "…"


def _doubt_text(doubt, home):
    """What the user can do about one line MMM cannot read."""
    line = _short(doubt.line)
    if doubt.line.startswith(PREVIEW_EXTERNAL):
        command = doubt.line[len(PREVIEW_EXTERNAL):].rsplit(" ?B ", 1)[0]
        return (f"a personal cleaner starts the external command {quoted(command)}, whose effect cannot "
                "be checked. In BleachBit, untick this cleaner, then run the analysis again.")
    if doubt.after:
        return (f"the line {quoted(line)} follows the file {quoted(doubt.after, home)}: probably the end of a "
                f"file name that contains a line break, in the folder "
                f"{quoted(os.path.dirname(doubt.after), home)}. Rename or delete this file, then run "
                "the analysis again.")
    return (f"the line {quoted(line)} is unknown to MMM, perhaps from another version of BleachBit. "
            "Install BleachBit 6, or untick in BleachBit the option that prints it, then run the analysis again.")


def preview_verdict(output, home, homes=None, environ=None, cwd=None, language="", forced=""):
    """(can it run, explanation) from BleachBit's own preview.

    language: language_problem() of the preset, given as the reason when the
    preview cannot be read.
    """
    review = preview_review(output, home, homes, environ, cwd, forced)
    if review is None:
        return False, language or ("BleachBit settings not checked: the preview of BleachBit is incomplete, "
                                   "nothing was started. Run the analysis again.")
    found, doubts = review
    if found:
        shown = [quoted(path, home) for path in found[:3]]
        more = f" and {len(found) - 3} more" if len(found) > 3 else ""
        return False, ("Line not started, to protect Google Chrome: according to its own preview, BleachBit "
                       "would erase " + ", ".join(shown) + more + ". In BleachBit, untick "
                       "the box or the personal cleaner that targets these files, then run the analysis again.")
    if doubts and language and not doubts[0].line.startswith(PREVIEW_EXTERNAL):
        # Most likely a translated line: the forced language is the thing to change.
        return False, f"{language} First line that MMM cannot read: {quoted(_short(doubts[0].line), home)}."
    if doubts:
        more = f" ({len(doubts)} lines of this kind)" if len(doubts) > 1 else ""
        return False, ("BleachBit settings not checked, nothing was started: in the preview of BleachBit, "
                       + _doubt_text(doubts[0], home) + more)
    return True, ""


def running_applications(preset, home, processes, cleaners=None, uid=None):
    """Names of the open applications whose cleaner BleachBit will skip."""
    cleaners = load_cleaners(home) if cleaners is None else cleaners
    uid = os.getuid() if uid is None else uid
    found = []
    for identity in sorted({tick.partition(".")[0] for tick in preset.ticks}):
        for cleaner in cleaners.get(identity, []):
            for kind, value, same_user in cleaner.running:
                if kind == "exe":
                    active = any(value in item.names and (not same_user or item.uid == uid) for item in processes)
                else:
                    active = kind == "pathname" and bool(glob.glob(_expand(value, str(home))))
                if active and cleaner.label not in found:
                    found.append(cleaner.label)
    return found


def sensitive_choices(preset, cleaners):
    """What the preset erases on purpose, to be named in the confirmation."""
    text = []
    if "system.trash" in preset.ticks:
        text.append("trash emptied")
    names = {}
    for tick in sorted(preset.ticks):
        identity, _, option = tick.partition(".")
        if option in SENSITIVE_OPTIONS and identity != CHROME:
            for cleaner in cleaners.get(identity, []):
                names.setdefault(cleaner.label, []).append(SENSITIVE_OPTIONS[option])
    for label, items in sorted(names.items()):
        text.append(f"{label}: {', '.join(dict.fromkeys(items))} erased")
    return text
