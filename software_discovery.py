"""Software provenance discovery inspired by Update Scout.

This module inventories install sources and update routes. It never executes
an installer, shell snippet, or remote update script; the only programs run
are package managers, and “--version” of vasm and Ollama.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from version import APP_VERSION

API_HEADERS = {
    "User-Agent": "Mint-Migration-Manager/" + APP_VERSION,
    "Accept": "application/vnd.github+json",
}
_GITHUB_RE = re.compile(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/#\s]|$)", re.I)
_URL_RE = re.compile(r"https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", re.I)
_VERSION_RE = re.compile(r"(?<![0-9])v?([0-9]+(?:\.[0-9]+){1,4}(?:[-+][0-9A-Za-z.-]+)?)")


def _run(args: list[str], timeout: int = 5) -> str:
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           encoding="utf-8", errors="replace", check=False, timeout=timeout)
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _github_slug(url: str) -> str:
    value = str(url or "").strip()
    match = _GITHUB_RE.search(value)
    if not match:
        return ""
    owner, repo = match.group(1), match.group(2).removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        return ""
    return f"{owner}/{repo}"


def _safe_official_website(url: str) -> str:
    """Accept only a human-facing HTTPS page, never an installer or download endpoint."""
    value = str(url or "").strip()
    if not value:
        return ""
    try:
        parsed = urllib.parse.urlsplit(value)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        if (parsed.scheme != "https" or not host or parsed.username or parsed.password
                or parsed.query):
            return ""
        if host in {"github.com", "raw.githubusercontent.com", "api.github.com",
                    "img.shields.io", "badgen.net", "www.w3.org"}:
            return ""
        lower_path = path.lower()
        blocked_suffixes = (
            ".sh", ".bash", ".py", ".exe", ".msi", ".deb", ".rpm", ".appimage",
            ".tar", ".tar.gz", ".tar.xz", ".tar.zst", ".zip", ".7z", ".json",
        )
        if lower_path.endswith(blocked_suffixes):
            return ""
        if re.search(r"/(?:install|download)(?:/|$)", lower_path):
            return ""
        return f"https://{parsed.netloc}{path}".rstrip("/")
    except (TypeError, ValueError):
        return ""


def update_scout_folders(home: str | Path | None = None) -> dict[str, Path]:
    """Scout's own folders (data, state, config), found by its rule: XDG_*_HOME only when absolute.

    Update Scout was called Mint Update Scout: like the program itself, the folder with the former
    name is used while it is the only one that exists.
    """
    home = Path(home or Path.home())
    folders = {}
    for key, variable, default in (("data", "XDG_DATA_HOME", ".local/share"),
                                   ("state", "XDG_STATE_HOME", ".local/state"),
                                   ("config", "XDG_CONFIG_HOME", ".config")):
        value = os.environ.get(variable, "")
        base = Path(value) if value and "\0" not in value and os.path.isabs(value) else home / default
        current, former = base / "update-scout", base / "mint-update-scout"
        folders[key] = former if former.is_dir() and not os.path.lexists(current) else current
    return folders


def _scout_database_uri(path: Path) -> str:
    """Read-only address of Scout's history that leaves no file in its folder.

    Its database uses a write-ahead log: opening it “ro” creates -shm and -wal files next to it when
    Scout is closed. Without those files nobody has it open, and it can be read as it is.
    """
    path = path.resolve()
    in_use = any(os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm"))
    return path.as_uri() + ("?mode=ro" if in_use else "?mode=ro&immutable=1")


def _read_update_scout_history(database_path: str | Path | None = None) -> dict[str, Any]:
    """Read Scout's version history through a read-only SQLite connection."""
    path = Path(database_path) if database_path else update_scout_folders()["state"] / "history.sqlite3"
    empty = {
        "available": False, "read_only": True, "records": [],
        "records_count": 0, "matched_items": 0,
        "policy": (
            "History consulted read-only; the observations corroborate the versions "
            "but prove neither the compatibility with the target nor that it can be installed."
        ),
    }
    try:
        if path.is_symlink() or not path.is_file():
            return empty
        db = sqlite3.connect(_scout_database_uri(path), uri=True, timeout=1.0)
        try:
            columns = {
                row[1] for row in db.execute("PRAGMA table_info(version_history)")
            }
            required = {
                "item_id", "kind", "version", "first_seen_at",
                "last_seen_at", "source_date", "source",
            }
            if not required.issubset(columns):
                return {**empty, "error": "Scout schema missing or incompatible"}
            rows = db.execute(
                "SELECT item_id, kind, version, first_seen_at, last_seen_at, source_date, source "
                "FROM version_history WHERE kind IN ('installed','available') "
                "ORDER BY last_seen_at DESC LIMIT 5000"
            ).fetchall()
        finally:
            db.close()
        now = time.time()
        records = []
        for row in rows:
            item_id, kind, version, first_seen, last_seen, source_date, source = row
            if not all(isinstance(v, str) and v.strip() for v in (item_id, kind, version)):
                continue
            if kind not in {"installed", "available"}:
                continue
            try:
                last_seen_value = float(last_seen)
                first_seen_value = float(first_seen)
            except (TypeError, ValueError):
                continue
            records.append({
                "item_id": item_id[:256],
                "kind": kind,
                "version": version[:300],
                "first_seen_at": first_seen_value,
                "last_seen_at": last_seen_value,
                "source_date": str(source_date or "")[:100],
                "source": str(source or "")[:300],
                "fresh": 0 <= now - last_seen_value <= 14 * 86400,
            })
        return {
            **empty,
            "available": True,
            "records": records,
            "records_count": len(records),
            "fresh_records_count": sum(1 for record in records if record["fresh"]),
        }
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {**empty, "error": "Scout database inaccessible or unreadable"}


def _scout_ids_for_item(item: dict[str, Any]) -> set[str]:
    """Map Scout's stable item identifiers; never infer identity from a fuzzy name."""
    ids: set[str] = set()
    desktop_file = str(item.get("desktop_file", "") or "")
    if desktop_file:
        ids.add("manual:desktop:" + Path(desktop_file).name)
    name = str(item.get("name", "")).strip().casefold()
    kind = str(item.get("installer_kind", ""))
    target = str(item.get("target_path", "") or "")
    target_name = Path(target).name.casefold()
    if name in {"update scout", "mint update scout"}:
        ids.add("manual:mint-update-scout")
    if name == "vocalinux":
        ids.add("vocalinux")
    if kind == "pipx":
        ids.add("pipx:" + str(item.get("name", "")))
    if kind == "ollama_model":
        ids.add("ollama-model:" + str(item.get("name", "")))
    if kind == "wine" and "openmpt" in name:
        ids.add("wine:openmpt")
    if target_name == "vasmm68k_mot":
        ids.add("manual:vasm")
    if kind == "flatpak":
        app_id = str(item.get("name", ""))
        ids.update({f"flatpak:system:{app_id}", f"flatpak:user:{app_id}"})
    if kind == "apt" and name == "gh":
        ids.add("gh")
    if kind == "apt" and name == "bleachbit":
        ids.add("apt-upstream:bleachbit")
    if kind == "wine" and desktop_file:
        ids.add("wine:desktop:" + Path(desktop_file).name)
    if kind == "appimage" and target:
        ids.update({"manual:appimage:" + target, "uzdoom:" + str(Path(target).parent)})
    if kind == "local" and target:
        # A small script that starts an AppImage: Scout follows the AppImage, the catalogue the script.
        for started in _appimages_started_by(Path(target)):
            ids.update({"manual:appimage:" + str(started), "uzdoom:" + str(started.parent)})
    if item.get("account_program"):
        ids.add({"gh": "gh", "claude": "auto:claude"}[item["account_program"]])
    if kind == "manual_system" and target:
        # Scout names these by their folder: only that exact folder, or one holding the program, matches.
        places = [Path(target), *Path(target).parents]
        ids.update("manual:opt:" + place.name for place in places if place.parent == Path("/opt"))
        ids.update("manual:usr-local:" + str(place.relative_to("/usr/local")) for place in places
                   if Path("/usr/local") in place.parents)
        # /usr/local/Publisher/Product is one item here; Scout has one line per version folder in it.
        ids.update(f"manual:usr-local:{Path(target).relative_to('/usr/local')}/{version}"
                   for version in str(item.get("current_version", "")).split(", ")
                   if version and Path("/usr/local") in Path(target).parents)
        if target_name in {"node", "ollama", "gh"}:
            ids.add({"node": "manual:usr-local:node", "ollama": "ollama", "gh": "gh"}[target_name])
    return ids


def _appimages_started_by(script: Path) -> list[Path]:
    """AppImages a small launcher script names by their path; nothing for any other file."""
    try:
        if not script.is_file() or script.stat().st_size > 65536:
            return []
        data = script.read_bytes()
    except OSError:
        return []
    found = []
    for line in data.decode("utf-8", "replace").splitlines() if data.startswith(b"#!") else []:
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            continue
        for word in words:
            if word.lower().endswith(".appimage"):
                path = Path(os.path.expanduser(os.path.expandvars(word)))
                path = path if path.is_absolute() else script.parent / path
                if path not in found and path.is_file():
                    found.append(path)
    return found


PRODUCT_NAME = Path("/sys/class/dmi/id/product_name")


def _scout_known_elsewhere(records: list[dict[str, Any]], containers: list[str]) -> list[dict[str, str]]:
    """What Scout follows and that is not software to reinstall: a container, the firmware of this computer."""
    names = {str(row).split("\t", 1)[0].strip() for row in containers or []} - {""}
    try:
        product = PRODUCT_NAME.read_text(encoding="utf-8", errors="replace").strip().upper()
    except OSError:
        product = ""
    found = []
    for item_id in sorted({row["item_id"] for row in records}):
        kind, _, value = item_id.partition(":")
        if kind == "docker" and value in names:
            what, where = f"Docker container {value}", "see the Docker part of the package"
        elif kind == "lenovo-bios" and value and product.startswith(value.upper()):
            what, where = f"BIOS of this computer ({value})", "specific to this hardware, never migrated"
        else:
            continue
        summary = _scout_summary([row for row in records if row["item_id"] == item_id])
        found.append({"item_id": item_id, "what": what, "where": where,
                      "installed_version": summary["installed_version"],
                      "available_version": summary["available_version"]})
    return found


def scout_elsewhere_lines(scout: dict[str, Any]) -> list[str]:
    return [f"- Followed by Update Scout, outside this list: {item['what']}, version "
            f"{item['installed_version'] or 'unknown'}"
            + (f" (available: {item['available_version']})" if item["available_version"] else "")
            + f"; {item['where']}." for item in scout.get("known_elsewhere") or []]


def _still_available(installed: dict[str, Any], available: dict[str, Any]) -> bool:
    """True when Scout still offered this version the last time it looked at the program.

    Scout writes the installed and the available version in the same check, and leaves the old
    “available” row in place once the update is done: an older row is a past update, not a new one.
    """
    if not available:
        return False
    if not installed:
        return True
    return (available["version"] != installed["version"]
            and available["last_seen_at"] >= installed["last_seen_at"] - 1)


def _scout_summary(observations: list[dict[str, Any]]) -> dict[str, Any]:
    """What the last check of Scout said of one program."""
    observations = sorted(observations, key=lambda row: row.get("last_seen_at", 0))
    latest = {row["kind"]: row for row in observations}
    installed, available = latest.get("installed", {}), latest.get("available", {})
    last = observations[-1]
    return {
        "item_ids": sorted({row["item_id"] for row in observations}),
        "installed_version": installed.get("version", ""),
        "available_version": available["version"] if _still_available(installed, available) else "",
        "source": last.get("source", ""),
        "observed_at": last.get("last_seen_at", 0),
        # The last check counts, not the versions seen before it.
        "fresh": bool(last.get("fresh", False)),
        "history": observations[-10:],
    }


def _attach_update_scout(items: list[dict[str, Any]],
                              database_path: str | Path | None = None,
                              containers: list[str] | None = None) -> dict[str, Any]:
    """Attach exact-ID Scout observations and retain unmatched records as diagnostics."""
    scout = _read_update_scout_history(database_path)
    records = scout.get("records", [])
    matched = 0
    matched_ids = set()
    for item in items:
        identifiers = _scout_ids_for_item(item)
        observations = [
            row for row in records
            if row.get("item_id") in identifiers
            or (item.get("installer_kind") == "flatpak"
                and row.get("item_id", "").startswith("flatpak:")
                and row.get("item_id", "").endswith(":" + str(item.get("name", ""))))
        ]
        if not observations:
            continue
        item["update_scout"] = _scout_summary(observations)
        matched += 1
        matched_ids.update(row["item_id"] for row in observations)
    scout["matched_items"] = matched
    scout["matched_item_ids"] = sorted(matched_ids)
    scout["known_elsewhere"] = _scout_known_elsewhere(
        [row for row in records if row["item_id"] not in matched_ids], containers or [])
    matched_ids.update(item["item_id"] for item in scout["known_elsewhere"])
    scout["unmatched_item_ids"] = sorted({
        row["item_id"] for row in records if row["item_id"] not in matched_ids
    })
    # What Scout still followed at its last check, and this catalogue does not know under any name.
    last_check = max((row["last_seen_at"] for row in records), default=0)
    scout["unknown_to_catalog"] = sorted({
        row["item_id"] for row in records
        if row["kind"] == "installed" and row["item_id"] not in matched_ids
        and row["last_seen_at"] >= last_check - 86400
    })
    return scout


def _python_global_references(rows: list[str] | None) -> list[dict[str, str]]:
    """Keep pip's global freeze as a reference; never turn it into a bulk install list."""
    result = []
    for raw in rows or []:
        value = str(raw).strip()
        if not value or value.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^]]+\])?==(.+)$", value)
        result.append({
            "name": match.group(1) if match else value[:200],
            "version": match.group(2) if match else "",
            "freeze_entry": value[:500],
            "provenance": "not established by pip freeze",
            "reinstall_policy": (
                "check the DPKG owner and the target environment first; "
                "no automatic global installation"
            ),
        })
    return result


def _git_project(path: Path) -> tuple[str, str, str]:
    """Return repo slug, checkout root and proof from a local Git remote."""
    current = path if path.is_dir() else path.parent
    home = Path.home().resolve()
    for _ in range(5):
        if not current.is_dir():
            break
        root_text = _run(["git", "-C", str(current), "rev-parse", "--show-toplevel"], 3)
        if root_text:
            root = Path(root_text)
            remote = _run(["git", "-C", str(root), "remote", "get-url", "origin"], 3)
            slug = _github_slug(remote)
            if slug:
                return slug, str(root), "git remote origin"
            # Try other remotes without exposing their values in the catalog.
            names = _run(["git", "-C", str(root), "remote"], 3).splitlines()
            for name in names[:5]:
                value = _run(["git", "-C", str(root), "remote", "get-url", name], 3)
                slug = _github_slug(value)
                if slug:
                    return slug, str(root), f"git remote {name}"
            return "", str(root), "local Git repository without a verified GitHub remote"
        parent = current.parent
        if parent == current or current.resolve() == home:
            break
        current = parent
    return "", str(path.parent if path.is_file() else path), ""


def _read_project_metadata(root: Path, display_name: str) -> tuple[str, str, str]:
    """Find a uniquely supported GitHub URL and official HTTPS website in small docs."""
    if not root.is_dir():
        return "", "", ""
    github = set()
    websites = set()
    for relative in ("README.md", "README", "README.txt", "readme.md",
                     "pyproject.toml", "package.json", "CITATION.cff"):
        file = root / relative
        try:
            if not file.is_file() or file.stat().st_size > 256 * 1024:
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _GITHUB_RE.finditer(text):
            slug = _github_slug(match.group(0))
            if slug:
                github.add(slug)
        for url in _URL_RE.findall(text):
            clean = url.rstrip(").,;]")
            parsed = urllib.parse.urlsplit(clean)
            host = (parsed.hostname or "").lower()
            safe_website = _safe_official_website(clean)
            if safe_website:
                websites.add(safe_website)
    name_key = re.sub(r"[^a-z0-9]+", "", display_name.lower())
    exact = {slug for slug in github
             if re.sub(r"[^a-z0-9]+", "", slug.rsplit("/", 1)[-1].lower()) in
             {name_key, name_key.removesuffix("app"), name_key.removesuffix("linux")}}
    chosen = next(iter(exact)) if len(exact) == 1 else (next(iter(github)) if len(github) == 1 else "")
    website = next(iter(websites)) if len(websites) == 1 else ""
    return chosen, website, "local project documentation" if chosen else ""


def _latest_github_release(slug: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
        return {}
    base = f"https://api.github.com/repos/{slug}"
    request = urllib.request.Request(base + "/releases/latest", headers=API_HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            final = urllib.parse.urlsplit(response.geturl())
            if final.scheme != "https" or (final.hostname or "").lower() != "api.github.com":
                return {}
            payload = response.read(1_500_001)
        if len(payload) > 1_500_000:
            return {}
        data = json.loads(payload.decode("utf-8"))
        if isinstance(data, dict) and data.get("tag_name"):
            return {
                "tag": str(data.get("tag_name", "")),
                "published_at": str(data.get("published_at", "")),
                "release_url": str(data.get("html_url", f"https://github.com/{slug}/releases")),
                "assets": [
                    {"name": str(x.get("name", "")), "size": int(x.get("size", 0) or 0),
                     "download_url": str(x.get("browser_download_url", ""))}
                    for x in data.get("assets", [])[:30] if isinstance(x, dict)
                ],
                "discovery_method": "GitHub Releases API",
            }
    except (OSError, ValueError, urllib.error.URLError, TimeoutError):
        pass
    # Bounded public Atom fallback, parsed by XML structure rather than a loose regex.
    try:
        url = f"https://github.com/{slug}/releases.atom"
        request = urllib.request.Request(url, headers={"User-Agent": API_HEADERS["User-Agent"]})
        with urllib.request.urlopen(request, timeout=8) as response:
            final = urllib.parse.urlsplit(response.geturl())
            if final.scheme != "https" or (final.hostname or "").lower() != "github.com":
                return {}
            payload = response.read(1_000_001)
        if len(payload) > 1_000_000:
            return {}
        root = ET.fromstring(payload)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entry = root.find("atom:entry", ns)
        if entry is not None:
            tag = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
            stamp = (entry.findtext("atom:updated", default="", namespaces=ns) or "").strip()
            href = ""
            for link in entry.findall("atom:link", ns):
                candidate = link.get("href", "")
                parsed = urllib.parse.urlsplit(candidate)
                if (parsed.scheme == "https" and (parsed.hostname or "").lower() == "github.com"
                        and parsed.path.startswith(f"/{slug}/releases/tag/")):
                    href = candidate
                    break
            if tag:
                return {
                    "tag": tag, "published_at": stamp,
                    "release_url": href or f"https://github.com/{slug}/releases",
                    "assets": [], "discovery_method": "GitHub Releases Atom",
                }
    except (OSError, ValueError, ET.ParseError, urllib.error.URLError, TimeoutError):
        pass
    return {}


def _compare_versions(latest: str, current: str):
    """Return -1/0/1 or None for versions that cannot safely be compared."""
    try:
        from packaging.version import InvalidVersion, Version
        try:
            a, b = Version(str(latest).lstrip("v")), Version(str(current).lstrip("v"))
        except InvalidVersion:
            return None
        return (a > b) - (a < b)
    except ImportError:
        def key(value):
            match = re.fullmatch(r"v?([0-9]+(?:\.[0-9]+){1,4})", str(value or "").strip())
            return tuple(int(x) for x in match.group(1).split(".")) if match else None
        a, b = key(latest), key(current)
        if a is None or b is None:
            return None
        width=max(len(a),len(b))
        a=a+(0,)*(width-len(a)); b=b+(0,)*(width-len(b))
        return (a > b) - (a < b)



_GITHUB_EXACT_SEARCH_CACHE: dict[str, tuple[str, str]] = {}
_GITHUB_EXACT_SEARCH_LIMIT = 12


def _repo_name_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _search_github_exact(name_candidates: list[str]) -> tuple[str, str]:
    """Accept only a unique exact repository basename; reject homonyms."""
    for candidate in name_candidates[:3]:
        name=str(candidate or "").strip()
        key=_repo_name_key(name)
        if len(key)<4:
            continue
        if key in _GITHUB_EXACT_SEARCH_CACHE:
            result=_GITHUB_EXACT_SEARCH_CACHE[key]
            if result[0]:
                return result
            continue
        if len(_GITHUB_EXACT_SEARCH_CACHE)>=_GITHUB_EXACT_SEARCH_LIMIT:
            break
        url=("https://api.github.com/search/repositories?q="
             +urllib.parse.quote(name+" in:name")+"&per_page=10")
        try:
            request=urllib.request.Request(url,headers=API_HEADERS)
            with urllib.request.urlopen(request,timeout=5) as response:
                final=urllib.parse.urlsplit(response.geturl())
                if final.scheme!="https" or (final.hostname or "").lower()!="api.github.com":
                    _GITHUB_EXACT_SEARCH_CACHE[key]=("","")
                    continue
                raw=response.read(750_001)
            if len(raw)>750_000:
                raise ValueError("GitHub search response too large")
            data=json.loads(raw.decode("utf-8"))
            exact=[]
            for row in data.get("items",[]) if isinstance(data,dict) else []:
                if not isinstance(row,dict):
                    continue
                slug=_github_slug("https://github.com/"+str(row.get("full_name","")))
                basename=slug.rsplit("/",1)[-1] if slug else ""
                if slug and _repo_name_key(basename)==key:
                    exact.append(slug)
            exact=sorted(set(exact))
            result=((exact[0],"unique exact GitHub repository-name search")
                    if len(exact)==1 else ("",""))
            _GITHUB_EXACT_SEARCH_CACHE[key]=result
            if result[0]:
                return result
        except (OSError,ValueError,urllib.error.URLError,TimeoutError):
            _GITHUB_EXACT_SEARCH_CACHE[key]=("","")
    return "",""


def _openmpt_official_release() -> dict[str, Any]:
    """Read OpenMPT's official download page; do not download its installer."""
    url="https://openmpt.org/download"
    try:
        request=urllib.request.Request(url,headers={"User-Agent":API_HEADERS["User-Agent"]})
        with urllib.request.urlopen(request,timeout=6) as response:
            final=urllib.parse.urlsplit(response.geturl())
            if final.scheme!="https" or (final.hostname or "").lower()!="openmpt.org":
                return {}
            raw=response.read(500_001)
        if len(raw)>500_000:
            return {}
        page=raw.decode("utf-8","replace")
        match=re.search(
            r"The latest\s*<strong>stable release</strong>\s*is\s*OpenMPT\s*"
            r"<strong>([0-9]+(?:\.[0-9]+){2,3})</strong>\s*,?\s*released on\s*([^<]+)",
            page,re.I)
        if not match:
            return {"source_url":url,"discovery_method":"OpenMPT official page; version not parsed"}
        installer=""
        for href in re.findall(r"""href=["']([^"']*download_file\.php\?file=[^"']+)["']""",page,re.I):
            candidate=urllib.parse.urljoin(url,href)
            parsed=urllib.parse.urlsplit(candidate)
            if parsed.scheme=="https" and parsed.hostname=="openmpt.org" and parsed.path=="/download_file.php":
                installer=candidate
                break
        return {"tag":match.group(1),"published_at":match.group(2).strip(),
                "release_url":url,"installer_url":installer,"source_url":url,
                "discovery_method":"OpenMPT official download page"}
    except (OSError,ValueError,urllib.error.URLError,TimeoutError):
        return {}


def _vasm_current_version() -> str:
    binary=Path("/opt/amiga/bin/vasmm68k_mot")
    if not binary.is_file():
        return ""
    output=_run([str(binary),"-version"],timeout=4)
    match=re.search(r"vasm\s+([0-9][A-Za-z0-9.+_-]*)",output,re.I)
    return match.group(1) if match else ""

def _repo_version(root: Path) -> str:
    tag = _run(["git", "-C", str(root), "describe", "--tags", "--exact-match", "HEAD"], 3)
    if tag:
        return tag.lstrip("v")
    for name in ("engine.py", "version.py", "__init__.py", "pyproject.toml",
                 "package.json", "README.md", "README"):
        path = root / name
        try:
            if not path.is_file() or path.stat().st_size > 256 * 1024:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(
            r"(?mi)^\s*(?:APP_VERSION|__version__|VERSION)\s*[:=]\s*['\"](v?[0-9]+(?:\.[0-9]+){1,4}(?:[-+][0-9A-Za-z.-]+)?)['\"]",
            text,
        )
        if match:
            return match.group(1).lstrip("v")
    return ""


def _owner_package(executable: str) -> str:
    if not executable or not shutil.which("dpkg-query"):
        return ""
    output = _run(["dpkg-query", "-S", executable], 4)
    if not output:
        return ""
    return output.split(":", 1)[0].strip()


def _owned_paths(paths: list[Path]) -> set[str]:
    """Those of these paths that belong to a package, asked to dpkg only once."""
    if not paths or not shutil.which("dpkg-query"):
        return set()
    try:
        output = subprocess.run(
            ["dpkg-query", "-S", *map(str, paths)], capture_output=True, text=True,
            errors="replace", timeout=20, check=False, env={**os.environ, "LC_ALL": "C.UTF-8"},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line.rpartition(": ")[2].strip() for line in output.splitlines()}


# Programs whose own installer writes to /usr/local, with the page to get them from.
LOCAL_PREFIX = Path("/usr/local")
LOCAL_UNITS = Path("/etc/systemd/system")
KNOWN_LOCAL_PROGRAMS = {
    "node": ("Node.js", "https://nodejs.org/en/download"),
    "ollama": ("Ollama", "https://ollama.com/download/linux"),
    "gh": ("GitHub CLI", "https://cli.github.com/"),
}
STANDARD_LOCAL_FOLDERS = {"bin", "etc", "games", "include", "lib", "lib32", "lib64", "man", "sbin", "share", "src"}


def _node_version(prefix: Path) -> str:
    """Version written in the Node.js headers; nothing is executed."""
    try:
        text = (prefix / "include/node/node_version.h").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    parts = [re.search(rf"^#define NODE_{part}_VERSION\s+(\d+)", text, re.M)
             for part in ("MAJOR", "MINOR", "PATCH")]
    return ".".join(match.group(1) for match in parts) if all(parts) else ""


def _gh_version(path: Path) -> str:
    """Version of GitHub CLI, or "" when this program does not say it is GitHub CLI."""
    try:
        with path.open("rb") as stream:
            if stream.read(4) != b"\x7fELF":
                return ""
    except OSError:
        return ""
    answer = _run([str(path), "--version"], 5)
    match = re.match(r"gh version (\S+)", answer)
    return match.group(1) if match and "github.com/cli/cli" in answer else ""


def _account_programs(home: Path) -> list[dict[str, Any]]:
    """Command-line programs installed by hand for this account, which have no launcher in the menu.

    The presence of a file proves nothing, and helper tools abound there: only programs that say
    themselves what they are, GitHub CLI by its answer and Claude Code by its folder of versions.
    """
    found = []

    def program(key: str, name: str, target: Path, version: str, website: str, recommendation: str) -> None:
        item = _software_item(name, "local", "Installed by hand in the home folder", recommendation,
                              version, str(target))
        item.update({"account_program": key, "status": "installed by hand, outside APT",
                     "official_website": website, "confidence": "high"})
        found.append(item)

    for folder in (home / ".local/bin", home / "bin"):
        version = _gh_version(folder / "gh")
        if version:
            program("gh", "GitHub CLI", folder / "gh", version, "https://cli.github.com/",
                    "Install again from the official repository cli/cli or from the APT repository of GitHub CLI, then “gh auth login”.")
            found[-1].update({"repository": "cli/cli", "repository_evidence": "answer of gh --version",
                              "latest_release_url": "https://github.com/cli/cli/releases"})
            break
    versions = home / ".local/share/claude/versions"
    try:
        target = (home / ".local/bin/claude").resolve(strict=True)
        if target.parent == versions.resolve() and target.is_file():
            program("claude", "Claude Code", home / ".local/bin/claude", target.name, "https://claude.com/claude-code",
                    "Install again with the official installer of Claude Code, which then handles its updates.")
    except (OSError, RuntimeError):
        pass
    return found


def _local_units(folder: Path) -> list[tuple[str, str]]:
    """(unit, program) for the services written by hand or by an installer."""
    found = []
    try:
        units = sorted(folder.glob("*.service"))
    except OSError:
        return found
    for unit in units:
        try:
            if unit.is_symlink():
                continue
            text = unit.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in re.findall(r"^ExecStart=[-@:+!]*(\S+)", text, re.M):
            found.append((unit.name, line))
    return found


def _local_prefix_programs(prefix: Path, units: Path) -> list[dict[str, Any]]:
    """Programs installed by hand in /usr/local, that no package manager knows.

    One item per product: a folder of its own (/usr/local/Publisher/Product), or
    a compiled program of bin/ and sbin/. Scripts are not listed: they are
    copied with the system configuration.
    """
    products: dict[str, dict[str, Any]] = {}

    def product(name: str, target: Path, version: str = "", website: str = "") -> None:
        item = _software_item(
            name, "manual_system", f"Manual installation in {prefix}",
            "Install again from the publisher; the program is not in the package.",
            version, str(target))
        item["status"] = "installed by hand, outside APT"
        if website:
            item.update({"official_website": website, "confidence": "medium"})
        products[str(target)] = item

    try:
        folders = sorted(path for path in prefix.iterdir()
                         if path.is_dir() and not path.is_symlink() and path.name not in STANDARD_LOCAL_FOLDERS)
    except OSError:
        folders = []
    for folder in folders:
        try:
            children = sorted(path for path in folder.iterdir() if path.is_dir() and not path.is_symlink())
        except OSError:
            children = []
        # /usr/local/Publisher/Product/1.2 or /usr/local/Product/{bin,lib,…}
        versioned = [(child, [item.name for item in _safe_iterdir(child)
                              if item.is_dir() and re.fullmatch(r"\d+(?:\.\d+)+", item.name)])
                     for child in children]
        if any(versions for _child, versions in versioned):
            for child, versions in versioned:
                if versions:
                    product(child.name, child, ", ".join(sorted(versions)))
        else:
            versions = [child.name for child in children if re.fullmatch(r"\d+(?:\.\d+)+", child.name)]
            product(folder.name, folder, ", ".join(versions))

    for folder in (prefix / "bin", prefix / "sbin"):
        for path in _safe_iterdir(folder):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                with path.open("rb") as stream:
                    if stream.read(4) != b"\x7fELF":
                        continue
            except OSError:
                continue
            name, website = KNOWN_LOCAL_PROGRAMS.get(path.name, (path.name, ""))
            version = ""
            if path.name == "node":
                version = _node_version(prefix)
            elif path.name == "ollama":
                match = _VERSION_RE.search(_run([str(path), "--version"], 5))
                version = match.group(1) if match else ""
            elif path.name == "gh":
                version = _gh_version(path)
            product(name, path, version, website)

    for unit, program in _local_units(units):
        for target, item in products.items():
            if program == target or program.startswith(target + "/"):
                item.setdefault("services", []).append(unit)
                item["reinstall_recommendation"] += (
                    f" Related service: {unit}, copied as a reference in migration/system-config/.")
    return list(products.values())


def _safe_iterdir(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


def _desktop_entries() -> list[dict[str, str]]:
    roots = [Path.home() / ".local/share/applications", Path("/usr/share/applications")]
    results = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            paths = sorted(root.glob("*.desktop"))
        except OSError:
            continue
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "[Desktop Entry]" not in text:
                continue
            values: dict[str, str] = {}
            in_entry = False
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("["):
                    in_entry = line == "[Desktop Entry]"
                    continue
                if in_entry and "=" in line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    if key in {"Name", "Exec", "Comment", "URL", "Icon", "Type", "NoDisplay"}:
                        values.setdefault(key, value)
            if values.get("Type", "Application") != "Application" or values.get("NoDisplay") == "true":
                continue
            if values.get("Name") and values.get("Exec"):
                results.append({"desktop_file": str(path), **values})
    return results


def _exec_target(exec_line: str) -> str:
    """Program a launcher starts, or "". One odd launcher must never stop the whole analysis."""
    try:
        return _resolve_exec(exec_line)
    except (OSError, RuntimeError, ValueError):
        return ""  # unknown “~account”, name too long, unreadable folder


def _resolve_exec(exec_line: str) -> str:
    try:
        tokens = shlex.split(exec_line)
    except ValueError:
        return ""
    tokens = [x for x in tokens if not x.startswith("%")]
    if not tokens:
        return ""
    wine_index = next((i for i, token in enumerate(tokens)
                       if Path(token).name.lower() in {"wine", "wine64", "wine-stable"}), -1)
    if wine_index >= 0:
        exe = next((token for token in tokens[wine_index + 1:]
                    if token.lower().endswith(".exe")), "")
        if exe:
            return str(Path(exe).expanduser())
    # Resolve an interpreted launcher to its script, not to /usr/bin/python3.
    # This preserves provenance for locally installed Python desktop apps.
    for index, token in enumerate(tokens):
        base=Path(token).name.lower()
        if re.fullmatch(r"(?:python|python[0-9]+(?:\.[0-9]+)?|pypy[0-9]*)",base):
            for argument in tokens[index+1:]:
                if argument in {"-m","-c"}:
                    return ""
                if argument.startswith("-") or "=" in argument:
                    continue
                candidate=Path(argument).expanduser()
                if candidate.is_file():
                    return str(candidate.resolve())
                return ""
    wrappers = {"env", "gtk-launch", "sh", "bash", "zsh", "python", "python3"}
    for token in tokens:
        if Path(token).name.lower() in wrappers or "=" in token and token.split("=", 1)[0].isidentifier():
            continue
        if token.startswith("-"):
            continue
        if token.startswith("~/"):
            expanded=Path(token).expanduser()
            return str(expanded) if expanded.exists() else ""
        resolved = shutil.which(token)
        if resolved:
            return str(Path(resolved).resolve())
        expanded=Path(token).expanduser()
        return str(expanded) if token.startswith("/") and expanded.exists() else ""
    return ""


def _npx_launcher_package(target: str) -> tuple[str, str]:
    """Detect an npx launcher without executing it."""
    path=Path(target)
    try:
        if not path.is_file() or path.stat().st_size>256*1024:
            return "",""
        content=path.read_text(encoding="utf-8",errors="replace")
    except OSError:
        return "",""
    match=re.search(
        r"(?m)\bnpx\s+(?:--[^\s]+\s+)*"
        r"(?P<package>@[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+)"
        r"(?:@(?P<spec>latest|[0-9][A-Za-z0-9.+_-]*))?",
        content,
    )
    if not match:
        return "",""
    return match.group("package"),str(match.group("spec") or "")


def _npm_latest_release(package: str) -> dict[str, str]:
    """Read npm registry metadata for a package already named in a local launcher."""
    if not re.fullmatch(r"@[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+",package):
        return {}
    url="https://registry.npmjs.org/"+urllib.parse.quote(package,safe="")
    try:
        request=urllib.request.Request(url,headers={
            "User-Agent":API_HEADERS["User-Agent"],
            "Accept":"application/vnd.npm.install-v1+json",
        })
        with urllib.request.urlopen(request,timeout=6) as response:
            final=urllib.parse.urlsplit(response.geturl())
            if final.scheme!="https" or (final.hostname or "").lower()!="registry.npmjs.org":
                return {}
            raw=response.read(750_001)
        if len(raw)>750_000:
            return {}
        data=json.loads(raw.decode("utf-8"))
        latest=str((data.get("dist-tags") or {}).get("latest") or "")
        if not re.fullmatch(r"[0-9][A-Za-z0-9.+_-]*",latest):
            return {}
        return {
            "version":latest,
            "published_at":str((data.get("time") or {}).get(latest) or ""),
            "url":"https://www.npmjs.com/package/"+package,
            "registry_url":url,
        }
    except (OSError,ValueError,urllib.error.URLError,TimeoutError):
        return {}


def _vocalinux_install_context() -> tuple[str,str,str,str]:
    """Use Update Scout's known publisher route and local version evidence."""
    install_dir=Path.home()/".local/share/vocalinux-install"
    slug,root,proof=_git_project(install_dir)
    if slug.casefold()!="vocahq/vocalinux":
        # This explicit project mapping is based on Update Scout's
        # publisher-specific scanner; it is not a fuzzy name-only guess.
        slug="VocaHQ/vocalinux"
        proof="known publisher-specific alias from Update Scout"
        root=str(install_dir)
    binary=shutil.which("vocalinux")
    current=""
    if binary:
        output=_run([binary,"--version"],timeout=8)
        match=re.search(
            r"\bvocalinux\s+v?([0-9]+(?:\.[0-9]+){1,4}(?:[-+][0-9A-Za-z.-]+)?)",
            output,re.I)
        if match:
            current=match.group(1)
    return slug,root,proof,current


def _installer_kind(entry: dict[str, str], target: str) -> tuple[str, str, str]:
    low = (entry.get("Exec", "") + " " + target).lower()
    if "waydroid-mint-launch" in low or "waydroid." in entry.get("desktop_file", "").lower():
        return "waydroid", "Google Play / Waydroid", "Install Waydroid again, then the Android applications from their store."
    if "flatpak run" in low:
        # Identifiers are case-sensitive: org.gimp.gimp does not exist.
        match = re.search(r"flatpak\s+run\s+(?:--[^\s]+\s+)*([A-Za-z0-9_.-]+\.[A-Za-z0-9_.-]+)",
                          entry.get("Exec", "") + " " + target, re.I)
        return "flatpak", (match.group(1) if match else "Flatpak"), "Install again from the original Flatpak remote."
    if "snap run" in low or "/snap/" in low:
        return "snap", "Snap Store", "Install again with Snap after checking that it is available."
    if "wine " in low or "wine64 " in low or target.lower().endswith(".exe"):
        return "wine", "Wine / Windows publisher", "Install Wine again, then the Windows application from its publisher."
    if target.lower().endswith(".appimage"):
        return "appimage", "AppImage", "Download the official AppImage if a reliable source is identified."
    # Standard executable locations are package-manager territory. Avoid one
    # dpkg-query subprocess per launcher; reserve ownership lookups for unusual
    # paths such as /opt and /usr/local.
    if target.startswith(("/usr/bin/","/bin/","/usr/sbin/","/sbin/","/usr/lib/")):
        return "apt", "APT system package", "Install the package again from the compatible repositories."
    owner = _owner_package(target)
    if owner:
        return "apt", owner, "Install the package again from the compatible APT repositories."
    if target.startswith(str(Path.home())):
        return "local", "Local installation", "Look for a release or an official page; copy locally only without a reliable source."
    if target.startswith("/opt/") or target.startswith("/usr/local/"):
        return "manual_system", "Manual system installation", "Prefer the official installer; do not copy /opt or /usr/local as a whole."
    return "unknown", "Source to be identified", "Identify the publisher and the official source before any new installation."


def _software_item(name: str, kind: str, source: str, recommendation: str,
                   current: str = "", target: str = "", desktop_file: str = "") -> dict[str, Any]:
    return {
        "name": name,
        "installer_kind": kind,
        "source": source,
        "current_version": current,
        "target_path": target,
        "desktop_file": desktop_file,
        "repository": "",
        "repository_evidence": "",
        "official_website": "",
        "latest_version": "",
        "latest_release_date": "",
        "latest_release_url": "",
        "download_assets": [],
        "status": "source to be checked",
        "reinstall_recommendation": recommendation,
        "local_copy_required": False,
        "confidence": "low",
    }


def discover_software(packages: dict[str, Any] | None = None,
                      local_executables: list[str] | None = None,
                      scout_database_path: str | Path | None = None) -> dict[str, Any]:
    """Create a deduplicated, provenance-aware software migration catalog."""
    packages = packages or {}
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    release_cache: dict[str, dict[str, Any]] = {}

    def latest_release(slug: str) -> dict[str, Any]:
        if slug not in release_cache:
            release_cache[slug] = _latest_github_release(slug)
        return release_cache[slug]

    def add(item: dict[str, Any]) -> None:
        key = (str(item.get("installer_kind", "")), str(item.get("name", "")).casefold())
        if key not in seen:
            seen.add(key)
            items.append(item)

    dpkg_by_name={}
    for row in packages.get("dpkg",[]) or []:
        if isinstance(row,dict) and row.get("name"):
            dpkg_by_name[str(row["name"]).split(":",1)[0]]=row
    for package in packages.get("apt_manual", []) or []:
        name = str(package).strip()
        if name and re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9-]+)?", name):
            row=dpkg_by_name.get(name.split(":",1)[0],{})
            item=_software_item(name,"apt","APT",
                "Install again if available in the compatible repositories; its updates remain handled by the Update Manager of Linux Mint.",
                str(row.get("version","")))
            item["installed_size_bytes"]=int(row.get("installed_size_bytes",0) or 0)
            item["status"]="managed by APT / Update Manager"
            item["confidence"]="high"
            add(item)
    for row in packages.get("flatpak", []) or []:
        fields = str(row).split("\t")
        if fields and fields[0]:
            item = _software_item(fields[0], "flatpak", fields[4] if len(fields) > 4 else "unknown remote",
                                  "Install again from the same remote, after a check.")
            item.update({"current_version": fields[1] if len(fields) > 1 else "",
                         "branch": fields[2] if len(fields) > 2 else "",
                         "architecture": fields[3] if len(fields) > 3 else "",
                         "origin": fields[4] if len(fields) > 4 else "",
                         "installation": fields[5] if len(fields) > 5 else "",
                         "ref": fields[6] if len(fields) > 6 else "",
                         "confidence":"high","status":"managed by Flatpak"})
            add(item)
    for row in packages.get("snap", []) or []:
        fields=str(row).split()
        if len(fields)>=2 and fields[0].lower() not in {"name","snapd"}:
            add(_software_item(fields[0],"snap","Snap Store",
                "Install again with Snap if the package exists.",fields[1]))
    pipx = packages.get("pipx", {}) or {}
    if isinstance(pipx, dict):
        for name, details in pipx.items():
            metadata = details.get("metadata", {}) if isinstance(details, dict) else {}
            version = (metadata.get("main_package") or {}).get("package_version", "")
            item=_software_item(str(name), "pipx", "PyPI / pipx",
                                "Build the environment again with pipx, without copying the old virtualenv.",
                                str(version))
            item["confidence"]="medium"
            item["status"]="managed by pipx; source package to be checked"
            add(item)
    for extension in packages.get("vscode", []) or []:
        identity, _, version = str(extension).partition("@")
        if identity:
            item=_software_item(identity, "vscode_extension", "Visual Studio Marketplace",
                                "Install the extension again by its official identifier.", version)
            item["confidence"]="high"
            item["status"]="managed by VS Code"
            add(item)
    for package in packages.get("npm_global", []) or []:
        text=str(package).strip()
        match=re.search(r"(@?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)@([0-9][A-Za-z0-9.+_-]*)",text)
        if match:
            item=_software_item(match.group(1),"npm","npm registry",
                                "Install again according to the global scope and the compatible version.",match.group(2))
            item["confidence"]="medium"
            item["status"]="npm registry to be checked"
            add(item)
    for package in packages.get("cargo", []) or []:
        match=re.match(r"^\s*([A-Za-z0-9_.-]+)\s+v?([0-9][A-Za-z0-9.+_-]*):",str(package))
        if match:
            item=_software_item(match.group(1),"cargo","crates.io / cargo",
                                "Build again with cargo install if available.",match.group(2))
            item["confidence"]="medium"
            item["status"]="crates.io registry to be checked"
            add(item)
    for model in packages.get("ollama", []) or []:
        name = str(model).split()[0] if str(model).split() else ""
        if name and name.lower() not in {"name", "model"}:
            item=_software_item(name, "ollama_model", "Ollama registry",
                                "Download the model on the target only after approval.", str(model))
            item["confidence"]="medium"
            item["status"]="model available from Ollama"
            add(item)

    for entry in _desktop_entries():
        name = entry["Name"].strip()
        target = _exec_target(entry.get("Exec", ""))
        npx_package,npx_spec=_npx_launcher_package(target) if target else ("","")
        if npx_package:
            kind="npm"
            source="npm registry — "+npx_package
            recommendation=(
                "Create the small launcher again with npx from the official npm registry. "
                "The local script only contains an npx command; it is not necessary "
                "to back it up as an installed application."
            )
        else:
            kind, source, recommendation = _installer_kind(entry, target)
        if kind == "waydroid":
            continue
        current_seed=""
        vocalinux_slug=""
        vocalinux_root=""
        vocalinux_proof=""
        is_vocalinux=("vocalinux" in name.casefold()
                      or Path(target).name.casefold() in {"vocalinux","vocalinux-gui"})
        if is_vocalinux and not npx_package:
            vocalinux_slug,vocalinux_root,vocalinux_proof,current_seed=_vocalinux_install_context()
        item = _software_item(name, kind, source, recommendation,
                              current=current_seed or (("@"+npx_spec) if npx_spec else ""),
                              target=target,desktop_file=entry["desktop_file"])
        item["launcher_url"] = entry.get("URL", "")
        if npx_package:
            latest_npm=_npm_latest_release(npx_package)
            item.update({
                "npm_package":npx_package,
                "update_policy":"resolved by npx at each launch" if npx_spec=="latest" else "npx",
                "official_website":latest_npm.get("url","https://www.npmjs.com/package/"+npx_package),
                "latest_release_url":latest_npm.get("url","https://www.npmjs.com/package/"+npx_package),
                "latest_version":latest_npm.get("version",""),
                "latest_release_date":latest_npm.get("published_at",""),
                "release_discovery_method":"npm registry metadata" if latest_npm else "",
                "confidence":"high",
                "status":"automatic update at the start through npx @latest"
                        if npx_spec=="latest" else "npx launcher — version to be resolved",
                "local_copy_required":False,
            })
        elif target and kind in {"local", "manual_system", "appimage", "unknown", "wine"}:
            path = Path(target)
            if is_vocalinux:
                slug,root_text,proof=vocalinux_slug,vocalinux_root,vocalinux_proof
            else:
                slug, root_text, proof = _git_project(path)
            root = Path(root_text)
            doc_slug, website, doc_proof = _read_project_metadata(root, name)
            if not slug and doc_slug:
                slug, proof = doc_slug, doc_proof
            if not slug and not website and not entry.get("URL") and kind != "wine":
                # Same name is not proof: kept apart, never as the source.
                candidate,_candidate_proof=_search_github_exact([
                    name,Path(target).stem if target else "",
                ])
                if candidate:
                    item["repository_candidate"]=candidate
            if slug:
                item.update({
                    "repository": slug,
                    "repository_evidence": proof,
                    "official_website": website or _safe_official_website(entry.get("URL", "")),
                    "latest_release_url": f"https://github.com/{slug}/releases",
                    "confidence": "high" if proof.startswith("git remote") else "medium",
                    "current_version": _repo_version(root),
                })
                release = latest_release(slug)
                if release:
                    item.update({
                        "latest_version": release.get("tag", ""),
                        "latest_release_date": release.get("published_at", ""),
                        "latest_release_url": release.get("release_url", item["latest_release_url"]),
                        "download_assets": release.get("assets", []),
                        "release_discovery_method": release.get("discovery_method", ""),
                    })
                    item["status"] = "upstream version identified"
                    if item["current_version"] and item["latest_version"]:
                        comparison=_compare_versions(item["latest_version"],item["current_version"])
                        if comparison==1:
                            item["status"]="manual update to be reviewed"
                        elif comparison==0:
                            item["status"]="up to date"
                        elif comparison==-1:
                            item["status"]="local version more recent"
                        else:
                            item["status"]="versions cannot be compared"
                else:
                    item["status"] = "repository identified, release not checked"
                if is_vocalinux:
                    item["source"]="GitHub — VocaHQ/vocalinux"
                    item["repository"]="VocaHQ/vocalinux"
                    item["repository_evidence"]=proof
                    item["official_website"]="https://github.com/VocaHQ/vocalinux"
                    item["current_version"]=current_seed
                    item["local_copy_required"]=False
                    item["runtime_data_path"]=str(Path.home()/".local/share/vocalinux")
                    item["runtime_data_policy"]=(
                        "Do not copy the virtualenv or the local models by default. "
                        "Create the environment again with the official installer and download "
                        "the compatible models; the custom models need a separate decision."
                    )
                    item["reinstall_recommendation"]=(
                        "Install again from the official repository VocaHQ/vocalinux, with a new virtualenv. "
                        "Do not transfer the old virtualenv; download the models of the official catalogue "
                        "again. Review any custom model separately before a transfer."
                    )
                else:
                    item["reinstall_recommendation"] = (
                        "Fetch the official compatible release from GitHub; check the architecture, the "
                        "signature/SHA-256 and the installation procedure. Never run a remote script automatically."
                    )
            elif website or entry.get("URL"):
                item["official_website"] = website or _safe_official_website(entry.get("URL", ""))
                item["confidence"] = "medium"
                item["status"] = "publisher site identified, version to be looked up"
            elif kind in {"local", "manual_system", "appimage", "unknown"}:
                item["local_copy_required"] = True
                item["status"] = "official source not identified — local copy to be reviewed"
                item["reinstall_recommendation"] = (
                    "No sufficiently reliable official source was identified. "
                    "Review the application locally and keep only its own folder, "
                    "not the whole of /opt, /usr/local or the home folder."
                )
                if item.get("repository_candidate"):
                    item["reinstall_recommendation"] += (
                        f" A GitHub repository has the same name ({item['repository_candidate']}), "
                        "without proof that it is this program: to be confirmed before any use."
                    )
        elif kind in {"apt", "flatpak", "snap"}:
            item["confidence"] = "high"
            item["status"] = "managed by the package store"
            item["official_website"] = entry.get("URL", "")
        add(item)

    # Standalone AppImages can exist without a desktop launcher. Inspect only
    # the two known user application folders; never recursively walk the whole
    # home, /usr/local/bin or every arbitrary executable.
    for app_root in (Path.home() / "Applications", Path.home() / "AppImages"):
        if not app_root.is_dir():
            continue
        try:
            appimages = sorted(app_root.rglob("*.AppImage"))
        except OSError:
            appimages = []
        for path in appimages[:250]:
            if not path.is_file():
                continue
            name = path.stem
            item = _software_item(name, "appimage", "local AppImage",
                                  "Look for an official source and a new compatible AppImage.",
                                  target=str(path))
            slug, root_text, proof = _git_project(path)
            root = Path(root_text)
            doc_slug, website, doc_proof = _read_project_metadata(root, name)
            if not slug and doc_slug:
                slug, proof = doc_slug, doc_proof
            if slug:
                item.update({"repository":slug,"repository_evidence":proof,
                             "latest_release_url":f"https://github.com/{slug}/releases",
                             "confidence":"high" if proof.startswith("git remote") else "medium"})
                release = latest_release(slug)
                if release:
                    item.update({"latest_version":release.get("tag",""),
                                 "latest_release_date":release.get("published_at",""),
                                 "latest_release_url":release.get("release_url",item["latest_release_url"]),
                                 "download_assets":release.get("assets",[]),
                                 "release_discovery_method":release.get("discovery_method",""),
                                 "status":"GitHub release identified"})
            elif website:
                item.update({"official_website":website,"confidence":"medium",
                             "status":"publisher site identified, version to be looked up"})
            else:
                item.update({"local_copy_required":True,
                             "status":"official source not identified — AppImage to be reviewed"})
            add(item)

    # /opt contains manually installed applications and development tools.
    # Inventory one level only; never include its content wholesale.
    opt_root=Path("/opt")
    if opt_root.is_dir():
        opt_children=[path for path in _safe_iterdir(opt_root)
                      if path.is_dir() and path.name!="containerd"][:150]
        owned=_owned_paths(opt_children)
        for path in opt_children:
            if str(path) in owned:
                continue
            item=_software_item(path.name,"manual_system","Manual /opt folder",
                                "Look for the publisher, the version and the update mechanism before a new installation.",
                                target=str(path))
            slug, root_text, proof = _git_project(path)
            doc_slug, website, doc_proof = _read_project_metadata(path,path.name)
            if not slug and doc_slug:
                slug,proof=doc_slug,doc_proof
            if slug:
                root=Path(root_text)
                item.update({"repository":slug,"repository_evidence":proof,
                             "latest_release_url":f"https://github.com/{slug}/releases",
                             "confidence":"high" if proof.startswith("git remote") else "medium",
                             "current_version":_repo_version(root)})
                release=latest_release(slug)
                if release:
                    item.update({"latest_version":release.get("tag",""),
                                 "latest_release_date":release.get("published_at",""),
                                 "latest_release_url":release.get("release_url",item["latest_release_url"]),
                                 "download_assets":release.get("assets",[]),
                                 "release_discovery_method":release.get("discovery_method",""),
                                 "status":"GitHub release identified"})
            elif website:
                item.update({"official_website":website,"confidence":"medium",
                             "status":"publisher site identified, version to be looked up"})
            else:
                item.update({"local_copy_required":True,
                             "status":"official source not identified — /opt to be reviewed"})
            add(item)

    for item in _local_prefix_programs(LOCAL_PREFIX, LOCAL_UNITS):
        add(item)
    for item in _account_programs(Path.home()):
        release = latest_release(item["repository"]) if item["repository"] else {}
        if release:
            item.update({"latest_version": release.get("tag", ""),
                         "latest_release_date": release.get("published_at", ""),
                         "latest_release_url": release.get("release_url", item["latest_release_url"]),
                         "release_discovery_method": release.get("discovery_method", "")})
        add(item)

    vasm_binary=Path("/opt/amiga/bin/vasmm68k_mot")
    if vasm_binary.is_file():
        add({
            **_software_item(
                "vasmm68k_mot (Amiga)","manual_system","Official catalogue of Frank Wille",
                "See the official catalogue of Frank Wille; check the AmigaOS compatibility and the architecture before a new installation.",
                _vasm_current_version(),str(vasm_binary)),
            "official_website":"https://sun.hasenbraten.de/~frank/projects/",
            "latest_release_url":"https://sun.hasenbraten.de/~frank/projects/",
            "confidence":"medium","status":"publisher catalogue — version to be checked",
        })

    for item in items:
        if item.get("installer_kind")=="wine" and "openmpt" in str(item.get("name","")).casefold():
            release=_openmpt_official_release()
            if release:
                item.update({
                    "official_website":release.get("source_url","https://openmpt.org/download"),
                    "latest_version":release.get("tag",""),
                    "latest_release_date":release.get("published_at",""),
                    "latest_release_url":release.get("installer_url") or release.get("source_url",""),
                    "status":"official OpenMPT version identified",
                    "release_discovery_method":release.get("discovery_method",""),
                    "confidence":"high",
                    "reinstall_recommendation":(
                        "Install again from the official OpenMPT page under Wine. Check the Windows installer "
                        "and the target prefix; prefer a new prefix to the old one."
                    ),
                })

    # Do not infer application identity from the mere presence of an executable.
    # This avoids false positives from hundreds of helper tools in ~/.local/bin.

    python_global_reference = _python_global_references(
        packages.get("pip_global", []) if isinstance(packages, dict) else []
    )
    scout_history = _attach_update_scout(
        items, scout_database_path, packages.get("docker_containers"))

    counts: dict[str, int] = {}
    for item in items:
        kind = item["installer_kind"]
        counts[kind] = counts.get(kind, 0) + 1
    return {
        "schema_version": 2,
        "discovery_policy": (
            "Package managers and verified sources are reinstalled. GitHub releases are queried only "
            "when a repository is proven by a local Git remote or matching project documentation. "
            "Unknown local apps are flagged for selective review, never bulk-copied automatically. "
            "Update Scout history is read-only corroborating evidence, not proof of target compatibility. "
            "Global pip freeze entries are a reference only and are never replayed wholesale."
        ),
        "items": items,
        "counts_by_installer": counts,
        "python_global_reference": python_global_reference,
        "python_global_policy": (
            "Reference for information, from a global pip freeze; DPKG/PyPI provenance not established. "
            "Never install the whole list again. Review the needs of each application and "
            "create isolated environments again only when needed."
        ),
        "mint_update_scout": scout_history,
        "requires_manual_review": [x["name"] for x in items
                                   if x.get("local_copy_required") or x.get("confidence") == "low"],
    }


def local_application_roots(registry: dict[str, Any] | None) -> list[str]:
    """Return only app-specific folders or individual user launchers that lack a source."""
    registry=registry or {}
    roots: list[Path]=[]
    home=Path.home().resolve()
    home_apps=(home/"Applications").resolve()
    home_appimages=(home/"AppImages").resolve()
    home_bin=(home/"bin").resolve()
    local_bin=(home/".local/bin").resolve()
    home_games=(home/".local/share/games").resolve()

    for item in registry.get("items",[]):
        if not item.get("local_copy_required"):
            continue
        raw=str(item.get("target_path",""))
        if not raw:
            continue
        path=Path(raw)
        try:
            resolved=path.resolve(strict=True)
        except OSError:
            continue

        if home_apps==resolved or home_apps in resolved.parents:
            relative=resolved.relative_to(home_apps)
            root=home_apps/relative.parts[0] if relative.parts else home_apps
        elif home_appimages==resolved or home_appimages in resolved.parents:
            if not resolved.is_file() or resolved.suffix.lower()!=".appimage":
                item["local_copy_required"]=False
                item["status"]="AppImage not self-contained — manual installation required"
                continue
            root=resolved
        elif (home_bin==resolved or home_bin in resolved.parents
              or local_bin==resolved or local_bin in resolved.parents):
            # Individual scripts/programs only; never archive ~/bin or ~/.local/bin.
            if not resolved.is_file() or resolved.is_symlink() or resolved.stat().st_size>5*1024*1024:
                item["local_copy_required"]=False
                item["status"]="local launcher not self-contained — install it or create it again by hand"
                continue
            root=resolved
        elif home_games==resolved or home_games in resolved.parents:
            # Preserve one game-specific directory, never the whole ~/.local/share tree.
            relative=resolved.relative_to(home_games)
            if not relative.parts:
                item["local_copy_required"]=False
                item["status"]="games root too wide — copy refused"
                continue
            root=home_games/relative.parts[0]
        else:
            item["local_copy_required"]=False
            item["status"]="manual installation required — system folder or generic profile not copied"
            item["reinstall_recommendation"]=(
                "No generic copy of the system or of .local is allowed. "
                "Find the procedure of the publisher or select the application data explicitly."
            )
            continue

        if root.exists() and root not in roots:
            roots.append(root)

    unique: list[Path]=[]
    for candidate in sorted(roots,key=lambda x:len(x.parts)):
        if not any(candidate==parent or parent in candidate.parents for parent in unique):
            unique.append(candidate)
    return [str(x) for x in unique]
