#!/usr/bin/python3
"""A single exclusion rule, shared by the inventory and by the archive helper.

Everything is taken by default. A folder is only left out if it can be made
again *and* if this is proved: a marker file beside it or inside it, a known
path of one exact tool, or a cache name inside the profile of an application.
A name alone (“target”, “Cache”, “venv”…) is never enough among the documents
of the user. A file is never excluded because of its name.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"

# Known paths, relative to the home folder. Only these exact paths are concerned.
KNOWN_REGENERABLE = {
    ".cache": "cache made again by the applications",
    ".thumbnails": "thumbnails made again automatically",
    ".nv": "cache of the graphics driver, made again automatically",
    ".local/share/Trash": "trash",
    ".npm": "npm cache, downloaded again when needed",
    ".cargo/registry": "Cargo cache, downloaded again when needed",
    ".cargo/git": "Cargo cache, downloaded again when needed",
    ".rustup/toolchains": "Rust compilers, installed again by rustup",
    ".rustup/downloads": "rustup downloads",
    ".rustup/tmp": "temporary files of rustup",
    ".gradle/caches": "Gradle cache, downloaded again when needed",
    ".gradle/wrapper": "Gradle distributions, downloaded again",
    ".gradle/daemon": "logs of the Gradle daemon",
    ".gradle/native": "Gradle libraries, made again automatically",
    ".gradle/jdks": "JDKs downloaded by Gradle",
    ".m2/repository": "local Maven repository, downloaded again when needed",
    ".nuget/packages": "NuGet packages, downloaded again when needed",
    ".ollama/models": "Ollama models, to be downloaded again (ollama pull)",
    ".local/share/claude/versions": "Claude Code program, installed again by its installer",
    ".local/share/vocalinux/models": "speech models, downloaded again by Vocalinux",
}
# Session files, which belong to the session currently open.
SESSION_FILES = {
    ".ICEauthority": "token of the current session",
    ".Xauthority": "token of the current session",
    ".xsession-errors": "log of the current session",
    ".xsession-errors.old": "log of the previous session",
}
# Cache names recognised only inside the profiles of applications
# (hidden folders of the home folder, and ~/snap).
PROFILE_CACHE_NAMES = {
    "Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache", "GraphiteDawnCache",
    "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache", "GPUPersistentCache", "cache2",
    "startupCache", "Crash Reports", "Crashpad", ".cache", "__pycache__",
}
# Components that Chrome/Chromium downloads again; recognised only directly
# under a Chromium data folder (a “Local State” file is present).
CHROMIUM_COMPONENTS = {
    "component_crx_cache", "extensions_crx_cache", "optimization_guide_model_store",
    "OptGuideOnDeviceModel", "OptGuidePredictionModels", "OnDeviceHeadSuggestModel",
    "Safe Browsing", "WidevineCdm", "screen_ai", "SODA", "SODALanguagePacks", "WasmTtsEngine",
}
VSCODE_CONFIG_DIRS = ("Code", "Code - Insiders", "VSCodium", "Cursor")
VSCODE_REGENERABLE = {
    "CachedData": "VS Code cache, made again at the start",
    "CachedExtensionVSIXs": "downloaded VS Code extensions, available online again",
    "CachedProfilesData": "VS Code cache, made again at the start",
    "logs": "logs of VS Code",
}
VSCODE_EXTENSION_DIRS = (".vscode/extensions", ".vscode-insiders/extensions", ".vscode-oss/extensions")
TOOL_CACHE_NAMES = {".pytest_cache", ".mypy_cache", ".ruff_cache"}
VENV_ENTRIES = {
    "bin", "include", "lib", "lib64", "share", "etc", "man", "pyvenv.cfg", ".gitignore",
    "CACHEDIR.TAG", ".lock", "pipx_metadata.json", "pipx_shared.pth",
}
NODE_MARKERS = (".package-lock.json", ".yarn-integrity", ".modules.yaml", ".yarn-state.yml")
GRADLE_MARKERS = ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradlew")
RUST_MARKERS = ("Cargo.toml",)
MAVEN_MARKERS = ("pom.xml",)
# Never copied, wherever they come from: identity and passwords of the source computer.
FORBIDDEN_ETC_NAMES = {"shadow", "shadow-", "gshadow", "gshadow-", "machine-id"}

NETWORK_FILESYSTEMS = {
    "cifs", "smb3", "smbfs", "nfs", "nfs4", "afs", "ceph", "glusterfs", "9p", "davfs", "ncpfs",
}


def _exists(path):
    return os.path.lexists(path)


def _is_file(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_real_dir(path):
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def is_cachedir_tagged(path):
    """True when the directory carries the standard CACHEDIR.TAG signature."""
    tag = os.path.join(path, "CACHEDIR.TAG")
    if not _is_file(tag):
        return False
    try:
        with open(tag, "rb") as stream:
            return stream.read(len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False


def is_virtual_environment(path):
    """A Python venv holding nothing but what `python -m venv` and pip create."""
    if not _is_file(os.path.join(path, "pyvenv.cfg")):
        return False
    try:
        names = os.listdir(path)
    except OSError:
        return False
    return "lib" in names and all(name in VENV_ENTRIES for name in names)


def virtual_environment_packages(path):
    """List “name==version” for a venv, so that leaving it out loses nothing."""
    packages = set()
    root = Path(path) / "lib"
    try:
        candidates = list(root.glob("python*/site-packages/*.dist-info"))
    except OSError:
        return []
    for item in candidates:
        name, separator, version = item.name[:-len(".dist-info")].rpartition("-")
        if separator and name.lower() not in {"pip", "setuptools", "wheel"}:
            packages.add(f"{name}=={version}")
    return sorted(packages, key=str.lower)


def vscode_obsolete_extensions(extensions_dir):
    """Names VS Code itself marked obsolete and that extensions.json no longer uses.

    An unreadable or unexpected file yields an empty list: nothing is assumed.
    """
    base = Path(extensions_dir)
    try:
        obsolete = json.loads((base / ".obsolete").read_text(encoding="utf-8"))
        installed = json.loads((base / "extensions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(obsolete, dict) or not isinstance(installed, list):
        return []
    referenced = set()
    for item in installed:
        if not isinstance(item, dict):
            return []
        name = item.get("relativeLocation")
        location = item.get("location")
        if not name and isinstance(location, dict):
            name = os.path.basename(str(location.get("path", "")))
        if not name:
            return []
        referenced.add(os.path.basename(str(name)).lower())
    return sorted(
        name for name, marked in obsolete.items()
        if marked is True and isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", name)
        and name.lower() not in referenced and _is_real_dir(base / name)
    )


def mounted_filesystems(mountinfo="/proc/self/mountinfo"):
    """Return {point de montage: type} from Linux mountinfo."""
    found = {}
    try:
        text = Path(mountinfo).read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return found
    for line in text.splitlines():
        before, separator, after = line.partition(" - ")
        left, right = before.split(), after.split()
        if not separator or len(left) < 5 or not right:
            continue
        point = left[4]
        for encoded, decoded in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
            point = point.replace(encoded, decoded)
        found[point] = right[0]
    return found


def _unescape_mount_field(text):
    for encoded, decoded in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        text = text.replace(encoded, decoded)
    return text


def mount_sources(mountinfo="/proc/self/mountinfo"):
    """Return {mount point: (partition, mounted folder)} from Linux mountinfo.

    The partition is the source device (/dev/…) or, for a mount without one, its major:minor
    number. The mounted folder is "/" when the whole file system is mounted there; a bind mount
    or a btrfs subvolume shows the folder of the file system it comes from."""
    found = {}
    try:
        text = Path(mountinfo).read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return found
    for line in text.splitlines():
        before, separator, after = line.partition(" - ")
        left, right = before.split(), after.split()
        if not separator or len(left) < 5 or len(right) < 2:
            continue
        source = _unescape_mount_field(right[1])
        identity = source if source.startswith("/dev/") else "dev:" + left[2]
        found[_unescape_mount_field(left[4])] = (identity, _unescape_mount_field(left[3]))
    return found


def filesystem_of(path, mounts):
    """Type of the filesystem holding path, from a mounted_filesystems() table."""
    text = os.path.realpath(path)
    best = ""
    for point in mounts:
        if (text == point or text.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
            best = point
    return mounts.get(best, "")


def is_network_filesystem(fs_type):
    """Network shares and user-space cloud mounts; fuseblk is a local NTFS disk."""
    return fs_type in NETWORK_FILESYSTEMS or fs_type == "fuse" or fs_type.startswith("fuse.")


ENCRYPTED_FOLDERS = {"fuse.gocryptfs", "fuse.cryfs", "fuse.encfs", "fuse.securefs"}


def separate_mount_label(fs_type):
    """What a mount that is_network_filesystem() leaves out really is, and where its content stays."""
    if fs_type in ENCRYPTED_FOLDERS:
        return ("encrypted folder open here",
                "its decrypted files are not copied; only the encrypted folder is, if it is in the "
                "selection: keep its password")
    return "network share", "its content stays on the share"


class ExclusionPolicy:
    """Decide, with a reason, whether one directory or session file is left out.

    raw_roots (Docker volumes, VM disks, Waydroid…) are never filtered:
    their content belongs to an application and is copied exactly.
    """

    def __init__(self, home, raw_roots=()):
        self.home = os.path.normpath(str(home)) if home else ""
        self.prefix = self.home.rstrip("/") + "/" if self.home else ""
        self.raw_roots = tuple(os.path.normpath(str(item)) for item in raw_roots)
        self._vscode = {}

    def in_raw_root(self, path):
        text = str(path)
        return any(text == root or text.startswith(root.rstrip("/") + "/") for root in self.raw_roots)

    def relative(self, path):
        """Path below the home directory, or None when it is elsewhere."""
        text = str(path)
        if not self.prefix or not text.startswith(self.prefix):
            return None
        return text[len(self.prefix):]

    @staticmethod
    def forbidden(path):
        """/etc secrets and identity of the source machine, never copied."""
        if "/etc/" not in str(path):
            return False
        parts = Path(path).parts
        name = parts[-1]
        return name.lower() in FORBIDDEN_ETC_NAMES or (
            "ssh" in parts[:-1] and name.startswith("ssh_host_"))

    def file_reason(self, path):
        """Only the few files that belong to the running session are left out."""
        relative = self.relative(path)
        return SESSION_FILES.get(relative) if relative is not None else None

    def reason(self, path):
        """Return the reason for leaving this real directory out, else None."""
        text = str(path)
        relative = self.relative(text)
        if relative is None or not relative or self.in_raw_root(text):
            return None
        known = KNOWN_REGENERABLE.get(relative)
        if known:
            return known
        name = os.path.basename(text)
        parent = os.path.dirname(text)
        parts = relative.split("/")
        hidden = parts[0].startswith(".") or parts[0] == "snap"
        # The files of an installed VS Code extension, or of a Windows program
        # under Wine, are the program itself: no name inside them is a cache.
        extension = len(parts) > 3 and "/".join(parts[:2]) in VSCODE_EXTENSION_DIRS
        in_profile = hidden and not extension and "drive_c" not in parts

        if in_profile:
            if name in PROFILE_CACHE_NAMES or name.startswith(".cache_"):
                return "cache of an application, made again automatically"
            if name == "CacheStorage" and os.path.basename(parent) == "Service Worker":
                return "offline cache of web sites, made again automatically"
            if name in CHROMIUM_COMPONENTS and _is_file(os.path.join(parent, "Local State")):
                return "component downloaded by the browser, fetched again automatically"
            if (name in VSCODE_REGENERABLE and len(parts) == 3 and parts[0] == ".config"
                    and parts[1] in VSCODE_CONFIG_DIRS):
                return VSCODE_REGENERABLE[name]
            if "/".join(parts[:-1]) in VSCODE_EXTENSION_DIRS:
                if parent not in self._vscode:
                    self._vscode[parent] = set(vscode_obsolete_extensions(parent))
                if name in self._vscode[parent]:
                    return "old version of an extension, abandoned by VS Code"

        # Anywhere in the home, but only with a proof next to or inside the folder.
        if name == "__pycache__":
            try:
                names = os.listdir(text)
            except OSError:
                return None
            if names and all(item.endswith((".pyc", ".pyo")) for item in names):
                return "compiled Python files, made again automatically"
            return None
        if name in TOOL_CACHE_NAMES and _is_file(os.path.join(text, "CACHEDIR.TAG")):
            return "cache of a Python tool, made again automatically"
        # Hidden folders hold installed programs, whose modules are not rebuilt.
        if name == "node_modules" and not hidden and (
                _is_file(os.path.join(parent, "package.json"))
                or any(_is_file(os.path.join(text, marker)) for marker in NODE_MARKERS)):
            return "Node.js modules, installed again from package.json"
        if name == "target":
            if any(_is_file(os.path.join(parent, marker)) for marker in RUST_MARKERS):
                return "Rust build, done again by cargo"
            if any(_is_file(os.path.join(parent, marker)) for marker in MAVEN_MARKERS):
                return "Maven build, done again by mvn"
        if name == ".gradle" and any(_is_file(os.path.join(parent, marker)) for marker in GRADLE_MARKERS):
            return "Gradle project cache, made again automatically"
        if is_virtual_environment(text):
            return "Python virtual environment, to be created again from its list of packages"
        if is_cachedir_tagged(text):
            return "cache declared by the application (CACHEDIR.TAG)"
        return None

    def separated(self, parent, child):
        """True when an excluded folder lies between parent and child.

        child must then stay a root of its own: walking parent would miss it.
        """
        parent_text, child_text = str(parent).rstrip("/"), str(child)
        if not child_text.startswith(parent_text + "/"):
            return False
        current = parent_text
        for part in child_text[len(parent_text) + 1:].split("/"):
            current = current + "/" + part
            if _is_real_dir(current) and self.reason(current):
                return True
        return False
