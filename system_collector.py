#!/usr/bin/python3
"""System configuration useful for a new installation, copied as a reference.

This module only reads. It is used twice: without privileges to show what will be
taken, then by the administrator helper at the time of the archive, which also
sees the files reserved to root (netplan Wi-Fi, ufw rules…). It never returns the
content of a file, only its path and the reason.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

ARCHIVE_ROOT = "migration/system-config"
ARCHIVE_FILES = ARCHIVE_ROOT + "/files"
ARCHIVE_INDEX = ARCHIVE_ROOT + "/INDEX.json"

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_FONT_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024

CATEGORIES = {
    "apt": "APT repositories and keys",
    "network": "Network and Wi-Fi",
    "mounts": "Mounts and access to the shares",
    "services": "Services, timers and scheduled tasks",
    "local": "Scripts and resources added in /usr/local",
    "modified": "Modified configuration files",
    "added": "Added configuration files",
    "account": "Account and Flatpak applications",
}

# Secrets and identity specific to the source machine: never copied.
NEVER_COPIED = re.compile(
    r"^/etc/(?:g?shadow-?|machine-id|ssh/ssh_host_.*|ssl/private/ssl-cert-snakeoil.*|"
    r"security/opasswd(?:\.old)?|brlapi\.key|"
    r"credstore(?:\.encrypted)?(?:/.*)?)$"
)
# Made again by the system or by its packages: a copy would bring nothing.
GENERATED = re.compile(
    r"^/etc/(?:(?:passwd|group|subuid|subgid)-?|\.pwd\.lock|\.updated|adjtime|mtab|"
    r"ld\.so\.cache|resolv\.conf|os-release|lsb-release|issue(?:\.net)?|localtime|"
    r"ca-certificates\.conf.*|"
    r"(?:alternatives|rc[0-9S]\.d|ssl/certs|ca-certificates|mono/certstore|\.java|"
    r"java-[^/]+|fonts/conf\.d|xml|linuxmint|console-setup|cups/ssl|pki/fwupd[^/]*|"
    r"libvirt/nwfilter|dictionaries-common|ld\.so\.conf\.d|update-motd\.d|"
    r"apparmor\.d/libvirt|\.git)(?:/.*)?|cups/subscriptions\.conf.*)$"
)
# These connection profiles are already part of the personal data.
ARCHIVED_ELSEWHERE = (
    "/etc/NetworkManager/system-connections", "/etc/NetworkManager/NetworkManager.conf",
    "/etc/wireguard", "/etc/openvpn", "/etc/ppp", "/etc/waydroid",
)
APT_LOCATIONS = (
    "/etc/apt/sources.list", "/etc/apt/sources.list.d", "/etc/apt/keyrings",
    "/etc/apt/trusted.gpg", "/etc/apt/trusted.gpg.d", "/etc/apt/preferences",
    "/etc/apt/preferences.d", "/etc/apt/auth.conf", "/etc/apt/auth.conf.d",
)


def _real(root, path):
    return os.path.join(str(root), str(path).lstrip("/")) if str(root) != "/" else str(path)


def _under(path, prefixes):
    return any(path == item or path.startswith(item.rstrip("/") + "/") for item in prefixes)


def dpkg_database(root="/"):
    """Return ({/etc file: package}, {conffile: (package, md5)}) from dpkg's own files."""
    owned, conffiles = {}, {}
    info = Path(_real(root, "/var/lib/dpkg/info"))
    try:
        names = [name for name in os.listdir(info) if name.endswith(".list")]
    except OSError:
        names = []
    for name in names:
        try:
            data = (info / name).read_bytes()
        except OSError:
            continue
        if b"/etc/" not in data:
            continue
        package = name[:-len(".list")]
        for line in data.splitlines():
            if line.startswith(b"/etc/"):
                owned.setdefault(os.fsdecode(line), package)
    try:
        status = Path(_real(root, "/var/lib/dpkg/status")).read_text(encoding="utf-8", errors="replace")
    except OSError:
        status = ""
    for block in status.split("\n\n"):
        package, inside = "", False
        for line in block.splitlines():
            if line.startswith("Package: "):
                package = line[9:].strip()
            elif line.startswith("Conffiles:"):
                inside = True
            elif inside and line.startswith(" "):
                fields = line.split()
                if len(fields) >= 2 and "obsolete" not in fields[2:]:
                    conffiles[fields[0]] = (package, fields[1])
            else:
                inside = False
    return owned, conffiles


def ucf_checksums(root="/"):
    """Distribution checksums of the files that ucf manages instead of dpkg."""
    found = {}
    try:
        text = Path(_real(root, "/var/lib/ucf/hashfile")).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return found
    for line in text.splitlines():
        digest, _, path = line.partition(" ")
        if path.strip():
            found[path.strip()] = digest
    return found


def _md5(path):
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def credential_files(root="/"):
    """Password files named by the CIFS lines of fstab/autofs. Values are never read."""
    found = []
    candidates = ["/etc/fstab"]
    try:
        candidates += ["/etc/" + name for name in sorted(os.listdir(_real(root, "/etc")))
                       if name.startswith("auto.")]
    except OSError:
        pass
    for source in candidates:
        try:
            text = Path(_real(root, source)).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            for raw in re.findall(r"\bcred(?:entials)?=([^,\s]+)", line):
                path = raw.replace("\\040", " ").strip("\"'")
                if path.startswith("/") and ".." not in Path(path).parts and path not in found:
                    found.append(path)
    return found


def signed_by_files(root="/"):
    """Key files named by the APT sources, wherever they are."""
    found = []
    files = [Path(_real(root, "/etc/apt/sources.list"))]
    try:
        files += sorted(Path(_real(root, "/etc/apt/sources.list.d")).iterdir())
    except OSError:
        pass
    for source in files:
        try:
            text = source.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in re.findall(r"signed-by\s*[=:]\s*([^\]\n]+)", text, re.IGNORECASE):
            for item in re.split(r"[\s,]+", raw):
                if item.startswith("/") and ".." not in Path(item).parts and item not in found:
                    found.append(item)
    return found


def _package_leftover(root, path, real):
    """Empty or automatic entries that packages create without owning them."""
    try:
        if os.path.islink(real) and path.startswith("/etc/systemd/"):
            # Enabling a packaged unit creates such a link; the lists of enabled
            # and masked units say the same thing. Links to local units are kept.
            target = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(real)))
            return target.startswith(("/usr/lib/systemd/", "/lib/systemd/", "/dev/null"))
        return path.startswith("/etc/apparmor.d/local/") and os.lstat(real).st_size == 0
    except OSError:
        return False


def collect(user="", home="", root="/"):
    """List the system files worth keeping, with a category and a plain reason.

    Returns {"items": [...], "not_copied": [...], "unreadable": [...]}. Each item
    has path, archive_path, category, reason, mode, owner, package, bytes, kind.
    """
    owned, conffiles = dpkg_database(root)
    ucf = ucf_checksums(root)
    items, not_copied, unreadable = {}, [], []
    total = 0
    home_prefix = (os.path.normpath(home).rstrip("/") + "/") if home else ""

    def add(path, category, reason, limit=MAX_FILE_BYTES):
        nonlocal total
        path = os.path.normpath(path)
        if path in items or NEVER_COPIED.match(path) or _under(path, ARCHIVED_ELSEWHERE):
            return
        if home_prefix and path.startswith(home_prefix):
            return  # the home folder is archived separately
        real = _real(root, path)
        try:
            info = os.lstat(real)
        except FileNotFoundError:
            return
        except OSError:
            unreadable.append({"path": path, "category": category, "reason": reason})
            return
        kind = "link" if stat.S_ISLNK(info.st_mode) else "file"
        if kind == "file":
            if not stat.S_ISREG(info.st_mode):
                return
            if info.st_size > limit or total + info.st_size > MAX_TOTAL_BYTES:
                not_copied.append({"path": path, "bytes": info.st_size,
                                   "reason": "system file too large for the reference copy"})
                return
            if not os.access(real, os.R_OK):
                unreadable.append({"path": path, "category": category, "reason": reason})
                return
            total += info.st_size
        package = owned.get(path) or (conffiles.get(path) or ("",))[0]
        items[path] = {
            "path": path, "archive_path": ARCHIVE_FILES + path, "category": category,
            "reason": reason, "mode": f"{stat.S_IMODE(info.st_mode):04o}",
            "owner": f"{info.st_uid}:{info.st_gid}", "package": package.split(":")[0],
            "bytes": info.st_size if kind == "file" else 0, "kind": kind,
            "restricted": kind == "file" and not info.st_mode & stat.S_IROTH,
        }

    def tree(path, category, reason, limit=MAX_FILE_BYTES):
        """Add one file, or every file below a directory, without following links."""
        real = _real(root, path)
        if os.path.isdir(real) and not os.path.islink(real):
            def failed(exc):
                shown = str(getattr(exc, "filename", "") or real)
                if str(root) != "/":
                    shown = "/" + os.path.relpath(shown, str(root))
                unreadable.append({"path": shown, "category": category, "reason": reason})
            for base, folders, files in os.walk(real, onerror=failed):
                folders.sort()
                links = [name for name in folders if os.path.islink(os.path.join(base, name))]
                shown = base if str(root) == "/" else "/" + os.path.relpath(base, str(root))
                for name in sorted(files) + links:
                    add(os.path.join(shown, name), category, reason, limit)
        else:
            add(path, category, reason, limit)

    for location in APT_LOCATIONS:
        tree(location, "apt", "APT repository, key or preference")
    for path in signed_by_files(root):
        add(path, "apt", "key named by an APT repository (signed-by)")
    tree("/etc/netplan", "network", "network and Wi-Fi connections (contains the Wi-Fi keys)")
    add("/etc/fstab", "mounts", "mounts of the source machine")
    for path in credential_files(root):
        add(path, "mounts", "credentials of a network share named by fstab")
    for name in dict.fromkeys(item for item in (user, "root") if item and "/" not in item):
        add("/var/spool/cron/crontabs/" + name, "services", "scheduled tasks (crontab)")
    if user and "/" not in user:
        add("/var/lib/AccountsService/users/" + user, "account", "settings of the account")
        add("/var/lib/AccountsService/icons/" + user, "account", "picture of the account")
    tree("/var/lib/flatpak/overrides", "account", "Flatpak permissions of the system")

    for folder in ("/usr/local/bin", "/usr/local/sbin"):
        try:
            names = sorted(os.listdir(_real(root, folder)))
        except OSError:
            continue
        for name in names:
            path = f"{folder}/{name}"
            real = _real(root, path)
            try:
                info = os.lstat(real)
                if stat.S_ISLNK(info.st_mode):
                    not_copied.append({"path": path, "bytes": 0, "reason":
                                       "link to a program installed by hand: " + os.readlink(real)})
                    continue
                with open(real, "rb") as stream:
                    script = stream.read(2) == b"#!"
            except OSError:
                continue
            if script:
                add(path, "local", "script added by hand")
            elif stat.S_ISREG(info.st_mode):
                not_copied.append({"path": path, "bytes": info.st_size,
                                   "reason": "program installed by hand, to be installed again from its source"})
    tree("/usr/local/etc", "local", "configuration added by hand")
    tree("/usr/local/share/ca-certificates", "local", "certificate added by hand")
    tree("/usr/local/share/applications", "local", "launcher added by hand")
    tree("/usr/local/share/fonts", "local", "font added by hand", MAX_FONT_BYTES)

    etc = _real(root, "/etc")

    def etc_failed(exc):
        shown = str(getattr(exc, "filename", "") or etc)
        if str(root) != "/":
            shown = "/" + os.path.relpath(shown, str(root))
        if not (NEVER_COPIED.match(shown) or GENERATED.match(shown) or _under(shown, ARCHIVED_ELSEWHERE)):
            unreadable.append({"path": shown, "category": "added", "reason": "folder reserved to root"})

    for base, folders, files in os.walk(etc, onerror=etc_failed):
        shown = base if str(root) == "/" else "/" + os.path.relpath(base, str(root))
        folders[:] = sorted(
            name for name in folders
            if not os.path.islink(os.path.join(base, name))
            and not GENERATED.match(f"{shown}/{name}") and not NEVER_COPIED.match(f"{shown}/{name}"))
        for name in sorted(files):
            path = f"{shown}/{name}"
            if path in items or GENERATED.match(path) or NEVER_COPIED.match(path):
                continue
            real = _real(root, path)
            known = conffiles.get(path)
            digest = known[1] if known else ucf.get(path)
            category = ("services" if path.startswith(("/etc/systemd/", "/etc/cron", "/etc/anacron"))
                        else "network" if path.startswith(("/etc/NetworkManager/", "/etc/ufw/", "/etc/hosts"))
                        else "mounts" if path.startswith(("/etc/auto.", "/etc/samba/"))
                        else "modified" if digest or path in owned else "added")
            if digest:
                try:
                    if os.path.islink(real) or _md5(real) == digest:
                        continue
                except OSError:
                    unreadable.append({"path": path, "category": category,
                                       "reason": "change to be checked with the administrator rights"})
                    continue
                add(path, category, "modified compared with the version of the package")
            elif path not in owned and not _package_leftover(root, path, real):
                add(path, category, "added: belongs to no package")

    ordered = sorted(items.values(), key=lambda item: (list(CATEGORIES).index(item["category"]), item["path"]))
    return {"items": ordered, "not_copied": not_copied,
            "unreadable": sorted({entry["path"]: entry for entry in unreadable}.values(),
                                 key=lambda entry: entry["path"]),
            "bytes": total}
