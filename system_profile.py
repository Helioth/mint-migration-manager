"""Structured, portable Linux desktop and system profile capture.

The profile is deliberately descriptive: it records settings and provenance,
not a restorable copy of /etc, the package database, or the user's whole home.
"""
from __future__ import annotations

import json
import locale
import os
import platform
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

PROFILE_SCHEMA_VERSION = 1

# Desktop settings, one readable file per namespace. The complete dump of all
# the other applications' settings goes with them, in DCONF_COMPLETE_FILE.
DCONF_COMPLETE_FILE = "system-profile/desktop/dconf-complete.dconf"
DCONF_PATHS = (
    "/org/cinnamon/",
    "/org/nemo/",
    "/org/gnome/desktop/interface/",
    "/org/gnome/desktop/background/",
    "/org/gnome/desktop/wm/preferences/",
    "/org/gnome/desktop/peripherals/keyboard/",
    "/org/gtk/settings/file-chooser/",
)
THEME_ASSET_PATHS = (
    ".themes",
    ".icons",
    ".local/share/fonts",
    ".local/share/cinnamon/applets",
    ".local/share/cinnamon/desklets",
    ".local/share/cinnamon/extensions",
    ".local/share/nemo/actions",
)


def _run(args: list[str], timeout: int = 8) -> str:
    try:
        result = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", check=False, timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


MAX_DUMP = 32_000_000


def _dump(namespace: str, timeout: int, problems: list[dict[str, str]]) -> str:
    """One settings dump, whole or not at all; what is missing is recorded in problems."""
    what = "settings of the desktop and of the applications " + ("(all)" if namespace == "/" else namespace)
    try:
        # Strict: a setting with a replaced byte would be loaded wrong on the new computer.
        done = subprocess.run(["dconf", "dump", namespace], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=False, timeout=timeout, env={**os.environ, "LC_ALL": "C"})
        payload = done.stdout.decode("utf-8").strip()
        error = done.stderr.decode("utf-8", "replace").strip() or f"code {done.returncode}"
    except subprocess.TimeoutExpired:
        problems.append({"what": what, "error": f"no answer within {timeout} s"})
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        problems.append({"what": what, "error": str(exc)})
        return ""
    if done.returncode:
        problems.append({"what": what, "error": error})
        return ""
    if len(payload) > MAX_DUMP:
        problems.append({"what": what, "error": "export too large, left out rather than cut"})
        return ""
    return payload


def _dconf_exports(problems: list[dict[str, str]] | None = None) -> dict[str, str]:
    """One dump per namespace, never cut: half a file of settings could not be told from a whole one."""
    if not shutil.which("dconf"):
        return {}
    problems = [] if problems is None else problems
    dumps = {namespace: _dump(namespace, 12, problems) for namespace in DCONF_PATHS}
    return {namespace: payload for namespace, payload in dumps.items() if payload}


def _dconf_complete(problems: list[dict[str, str]] | None = None) -> str:
    """Every user setting; never truncated, an oversized dump is left out instead."""
    if not shutil.which("dconf"):
        return ""
    return _dump("/", 20, [] if problems is None else problems)


def _desktop_environment() -> dict[str, Any]:
    session = os.environ.get("XDG_CURRENT_DESKTOP", "")
    session_type = os.environ.get("XDG_SESSION_TYPE", "")
    desktop = (session.split(":")[0] if session else "").strip()
    version = ""
    if desktop.lower() == "x-cinnamon" or "cinnamon" in desktop.lower():
        version = _run(["cinnamon", "--version"], timeout=5)
    return {
        "session": session,
        "session_type": session_type,
        "desktop": desktop,
        "desktop_version": version,
        "window_manager": os.environ.get("XDG_SESSION_DESKTOP", ""),
    }


def _wallpaper_assets(exports: dict[str, str]) -> list[str]:
    """Resolve local wallpaper files from selected Dconf appearance namespaces."""
    import urllib.parse
    import re
    found=[]
    for payload in exports.values():
        for raw in re.findall(r"""(?m)^\s*(?:picture-uri|picture-uri-dark)\s*=\s*['"]([^'"]+)""",payload):
            value=raw.strip()
            if value.startswith("file://"):
                path=Path(urllib.parse.unquote(urllib.parse.urlsplit(value).path))
            elif value.startswith("/"):
                path=Path(value)
            else:
                continue
            try:
                resolved=path.resolve(strict=True)
                if resolved.is_file() and Path.home().resolve() in resolved.parents:
                    if str(resolved) not in found:
                        found.append(str(resolved))
            except OSError:
                continue
    return found


def capture_system_profile() -> dict[str, Any]:
    """Collect portable machine, locale, time, desktop and service metadata."""
    os_release: dict[str, str] = {}
    for line in _read_text("/etc/os-release").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            os_release[key] = value.strip().strip('"')
    try:
        locale_name = locale.setlocale(locale.LC_ALL, "")
    except (locale.Error, ValueError):
        locale_name = os.environ.get("LANG", "")
    timezone = _run(["timedatectl", "show", "--property=Timezone", "--value"])
    ntp = _run(["timedatectl", "show", "--property=NTP", "--value"])
    ntp_synced = _run(["timedatectl", "show", "--property=NTPSynchronized", "--value"])
    localtime_link = ""
    try:
        localtime_link = os.readlink("/etc/localtime")
    except OSError:
        pass
    input_sources = _run(["setxkbmap", "-query"], timeout=5)
    problems: list[dict[str, str]] = []
    dconf_exports = _dconf_exports(problems)
    dconf_complete = _dconf_complete(problems)
    profile = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": {
            "distribution": os_release.get("PRETTY_NAME", platform.platform()),
            "version": os_release.get("VERSION_ID", ""),
            "codename": os_release.get("VERSION_CODENAME", ""),
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "hostname": platform.node(),
            "cpu": _run(["bash", "-lc", "lscpu | sed -n 's/^Model name:[[:space:]]*//p' | head -1"], 5),
            "gpu": _run(["bash", "-lc", "lspci -nn | grep -Ei 'VGA compatible|3D controller|Display controller'"], 6),
            "memory_bytes": _memory_bytes(),
        },
        "session": _desktop_environment(),
        "locale": {
            "active": locale_name,
            "lang": os.environ.get("LANG", ""),
            "language": os.environ.get("LANGUAGE", ""),
            "lc_all": os.environ.get("LC_ALL", ""),
            "keyboard_layout": input_sources,
        },
        "time": {
            "timezone": timezone,
            "ntp_enabled": ntp.lower() == "yes",
            "ntp_synchronized_at_capture": ntp_synced.lower() == "yes",
            "localtime_link": localtime_link,
            "policy": "Reapply through timedatectl on the target; never copy /etc/localtime or timesync configuration blindly.",
        },
        "services": {
            "enabled": _run(["systemctl", "list-unit-files", "--state=enabled", "--no-legend"], 15).splitlines(),
            "user_enabled": _run(["systemctl", "--user", "list-unit-files", "--state=enabled", "--no-legend"], 15).splitlines(),
        },
        "desktop_settings": {
            "format": "dconf",
            "namespaces": list(DCONF_PATHS),
            "files": {namespace: f"system-profile/desktop/{namespace.strip('/').replace('/', '__')}.dconf"
                      for namespace in dconf_exports},
            "complete_dump": DCONF_COMPLETE_FILE if dconf_complete else "",
            "restore_policy": (
                "Compare desktop, Cinnamon/Nemo versions and installed schemas first. "
                "Back up target dconf values, preview key changes, then load only compatible namespaces after approval."
            ),
        },
        "theme_assets": [
            {"source_path": str(Path.home() / rel), "archive_path": str(Path.home() / rel).lstrip("/")}
            for rel in THEME_ASSET_PATHS if (Path.home() / rel).exists()
        ],
        "wallpaper_assets": _wallpaper_assets(dconf_exports),
        "system_configuration_policy": (
            "No global /etc, /usr, /var or package database copy is required. The files that differ from "
            "their package are kept under migration/system-config/ as a reference; adapt them to the target."
        ),
    }
    profile["_dconf_exports"] = dconf_exports
    profile["_dconf_complete"] = dconf_complete
    profile["_problems"] = problems
    return profile


def _memory_bytes() -> int:
    for line in _read_text("/proc/meminfo").splitlines():
        if line.startswith("MemTotal:"):
            try:
                return int(line.split()[1]) * 1024
            except (ValueError, IndexError):
                return 0
    return 0


def write_system_profile(migration_dir: Path, profile: dict[str, Any]) -> None:
    """Write compact JSON and readable dconf dumps to the migration payload."""
    migration_dir = Path(migration_dir)
    profile_dir = migration_dir / "system-profile"
    desktop_dir = profile_dir / "desktop"
    desktop_dir.mkdir(parents=True, exist_ok=True)
    export_map = profile.pop("_dconf_exports", {})
    complete = profile.pop("_dconf_complete", "")
    profile.pop("_problems", None)
    (migration_dir / "SYSTEM-PROFILE.json").write_text(
        json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for namespace, payload in export_map.items():
        name = namespace.strip("/").replace("/", "__") + ".dconf"
        (desktop_dir / name).write_text(payload.rstrip() + "\n", encoding="utf-8")
    if complete:
        (migration_dir / DCONF_COMPLETE_FILE).write_text(complete.rstrip() + "\n", encoding="utf-8")
    (desktop_dir / "RESTORE-POLICY.md").write_text(
        "# Applying the desktop settings again\n\n"
        "One file for each family of settings, to be loaded with `dconf load /org/cinnamon/ < org__cinnamon.dconf`. "
        f"`{Path(DCONF_COMPLETE_FILE).name}` holds every setting, applications included: extract the sections "
        "you want from it, then `dconf load / < extract.dconf`.\n\n"
        "These exports describe the user preferences of Cinnamon, Nemo and GNOME.\n"
        "They are not a binary image of the Dconf database. On the target computer, "
        "check the session and the schemas, save the existing values, "
        "compare the keys, then apply again only the compatible settings that were "
        "explicitly approved. The names of themes, extensions, applets, "
        "wallpapers and paths must be resolved on the target before loading.\n",
        encoding="utf-8",
    )
