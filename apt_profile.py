#!/usr/bin/python3
"""Which APT packages were added by the user, and where do they come from?

`apt-mark showmanual` mixes the chosen software, the base of the distribution and
the kernels. The base is deduced from the data of this computer: the initial list of
the installer when it exists, otherwise the dependencies of the mint-meta-*
packages and the packages of priority standard or higher. A package installed from
another repository than those of Debian, Ubuntu and Linux Mint, or from a .deb
file, is never in the base. When in doubt, a package stays in the list of the user.
"""
from __future__ import annotations

import gzip
import os
import re
import subprocess
from pathlib import Path

INITIAL_STATUS = "/var/log/installer/initial-status.gz"
# 6.8.0-45 (Ubuntu, Linux Mint, Debian 12), 6.12.48+deb13 (Debian 13).
KERNEL_RELEASE = r"\d+\.\d+\.\d+(?:-\d+|\+deb\d+)"
KERNEL_PACKAGE = re.compile(rf"^linux-.*{KERNEL_RELEASE}")
KERNEL_META = re.compile(
    r"^linux-(?:image-|headers-|tools-)?(?:generic|lowlatency|virtual|oem|lts|hwe)(?:-.*)?$"
    r"|^linux-(?:image|headers)-(?:amd64|arm64|armmp|686|686-pae)$"
)
BASE_PRIORITIES = {"required", "important", "standard"}
# Release origins (“o=” of the Release files) of the distribution itself.
DISTRIBUTION_ORIGINS = {"Ubuntu", "linuxmint", "Debian"}
_FIELDS = ("binary:Package", "Architecture", "db:Status-Abbrev", "Version", "Priority",
           "Pre-Depends", "Depends", "Recommends", "Homepage")
# Up to the last “@” before the path: a password may itself contain one.
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/\s\[\]\"'<>]+@")


def mask_credentials(text):
    """Hide “user:password@” in every URL of a readable text."""
    return _URL_CREDENTIALS.sub("***@", str(text))


def mask_value(value):
    """Apply mask_credentials to every string of a JSON-like value."""
    if isinstance(value, str):
        return mask_credentials(value) if "://" in value else value
    if isinstance(value, dict):
        return {key: mask_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_value(item) for item in value]
    return value


def _run(args, timeout=60):
    try:
        done = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                              errors="replace", timeout=timeout, check=False,
                              env={**os.environ, "LC_ALL": "C.UTF-8"})
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def is_kernel_package(name):
    return bool(KERNEL_PACKAGE.match(name.split(":", 1)[0]))


def installed_packages(output, native):
    """Parse the dpkg-query answer into {name: {version, priority, needs}}."""
    found = {}
    for record in output.split("\x02"):
        fields = record.split("\x01")
        if len(fields) < 8 or fields[2][:2] not in ("ii", "hi"):  # Homepage, the ninth, may be absent
            continue
        name = fields[0].strip()
        if name.endswith(":" + native):
            name = name[:-len(native) - 1]
        found[name] = {
            "version": fields[3], "priority": fields[4], "architecture": fields[1],
            "held": fields[2][:1] == "h", "homepage": fields[8].strip() if len(fields) > 8 else "",
            # Only the first alternative is certain to be installed again by APT.
            "needs": [first for group in ",".join(fields[5:8]).split(",")
                      if (first := re.split(r"[\s(:\[|]", group.strip(), maxsplit=1)[0])],
        }
    return found


def dependency_closure(roots, packages):
    """Packages certain to come back with roots (depends and recommends)."""
    seen, stack = set(), [name for name in roots if name in packages]
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        suffix = ":" + name.split(":", 1)[1] if ":" in name else ""
        for needed in packages[name]["needs"]:
            for candidate in ((needed + suffix, needed) if suffix else (needed,)):
                if candidate in packages:
                    if candidate not in seen:
                        stack.append(candidate)
                    break
    return seen


def split_packages(manual, packages, initial=None, foreign=()):
    """Split the manual list into added / dependencies / kernels / base.

    foreign names the packages that do not come from the distribution's own
    repositories: their priority means nothing and they are never base.
    """
    foreign = set(foreign)
    metas = sorted(name for name in packages if name.startswith("mint-meta-"))
    if initial:
        base = set(initial)
        source = "initial list of the installer"
    else:
        base = dependency_closure(
            metas + [name for name, item in packages.items()
                     if item["priority"] in BASE_PRIORITIES and name not in foreign],
            packages)
        source = ("dependencies of the packages " + ", ".join(metas)) if metas else (
            "essential packages only (no mint-meta-* package)")
    base -= foreign
    kernels, rest = [], []
    for name in dict.fromkeys(manual):
        if is_kernel_package(name) or KERNEL_META.match(name):
            kernels.append(name)
        elif name not in base:
            rest.append(name)
    # A manual package that another added one brings back is listed apart. The
    # removal order guarantees that what remains still covers all the others.
    wanted_by = {}
    for name in packages:
        suffix = ":" + name.split(":", 1)[1] if ":" in name else ""
        for needed in packages[name]["needs"]:
            for candidate in ((needed + suffix, needed) if suffix else (needed,)):
                if candidate in packages:
                    if candidate != name:
                        wanted_by.setdefault(candidate, set()).add(name)
                    break
    pool = set(rest)
    added = [name for name in rest if not wanted_by.get(name, set()) & pool]
    covered = dependency_closure(added, packages)
    for name in rest:
        if name not in covered and name not in added:
            added.append(name)
            covered |= dependency_closure([name], packages)
    chosen = set(added)
    return {
        "added": sorted(added),
        "dependencies": sorted(name for name in rest if name not in chosen),
        "kernels": sorted(kernels),
        "mint_base": metas,
        "base_source": source,
    }


def parse_policy(output):
    """Read `apt-cache policy`: which repositories offer each package."""
    result, name, in_table, installed, version = {}, None, False, False, ""
    for line in output.splitlines():
        if line and not line[0].isspace() and line.endswith(":"):
            name, in_table, installed = line[:-1], False, False
            result[name] = {"candidate": "", "installed_from": [], "offered_by": [], "repository_versions": []}
        elif name is None:
            continue
        elif line.strip().startswith("Candidate:"):
            value = line.split(":", 1)[1].strip()
            result[name]["candidate"] = "" if value == "(none)" else value
        elif line.strip().startswith("Version table:"):
            in_table = True
        elif in_table:
            version_line = re.match(r"^ (?:\*\*\*|   ) (\S+) -?\d+", line)
            if version_line:
                installed, version = line.startswith(" ***"), version_line.group(1)
                continue
            match = re.match(r"^\s+-?\d+\s+(\S.*)$", line)
            if not match or match.group(1).startswith("/var/lib/dpkg/status"):
                continue
            if version not in result[name]["repository_versions"]:
                result[name]["repository_versions"].append(version)  # offered by a repository, not only dpkg
            fields = match.group(1).split()
            origin = mask_credentials(" ".join(fields[:2]))
            if origin not in result[name]["offered_by"]:
                result[name]["offered_by"].append(origin)
            if installed and origin not in result[name]["installed_from"]:
                result[name]["installed_from"].append(origin)
    return result


def newer(left, right):
    """True when Debian version `left` is newer than `right` (dpkg --compare-versions)."""
    try:
        return subprocess.run(["dpkg", "--compare-versions", left, "gt", right], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                              check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def newest(versions):
    best = ""
    for version in versions:
        if not best or newer(version, best):
            best = version
    return best


def upstream(version):
    """“6.0.6” for “1:6.0.6-0”: what the publisher calls it."""
    return re.sub(r"^\d+:", "", version).rsplit("-", 1)[0] if "-" in version else re.sub(r"^\d+:", "", version)


def newer_than_repository(item):
    """Status for a package newer than every repository version, or ""."""
    if not item.get("newer_than_repository"):
        return ""
    mine, theirs = item["version"], item["repository_version"]
    if upstream(mine) != upstream(theirs):
        mine, theirs = upstream(mine), upstream(theirs)
    where = (f"downloaded from the publisher ({item['homepage']}): install this version again from that site"
             if item.get("homepage") else "downloaded by hand: find this version again at its publisher")
    text = (f"more recent than the repository: {mine} installed, {theirs} in the repository; {where}, "
            f"otherwise the repository will install {theirs}")
    if item["name"] == "bleachbit":
        text += ("; to be done before the cleanup of Mint Migration Manager is used, because it checks the boxes of "
                 f"BleachBit for version 6 and refuses the BleachBit line with an older version")
    return text


def distribution_sources(output=None):
    """Repositories of the distribution itself, as “URI suite/component” (apt-cache policy)."""
    output = _run(["apt-cache", "policy"], 60) if output is None else output
    found, current = set(), None
    for line in (output or "").splitlines():
        match = re.match(r"^\s*-?\d+\s+(\S+)\s+(\S+)\s+\S+\s+Packages\s*$", line)
        if match:
            current = mask_credentials(f"{match.group(1)} {match.group(2)}")
        elif current and line.strip().startswith("release "):
            origin = re.search(r"(?:^|,)o=([^,]*)", line.strip()[len("release "):])
            if origin and origin.group(1) in DISTRIBUTION_ORIGINS:
                found.add(current)
            current = None
    return found


def origin_kind(origin, distribution):
    """“distribution”, “third-party repository” or “.deb file” for one parse_policy entry."""
    if not origin:
        return "unknown"
    repositories = origin["installed_from"] or origin["offered_by"]
    if not repositories:
        return ".deb file"
    return "distribution" if all(item in distribution for item in repositories) else "third-party repository"


def package_origins(names):
    names = list(names)
    return parse_policy(_run(["apt-cache", "policy", *names], 120) or "") if names else {}


def read_sources(root="/"):
    """Readable list of the APT sources; user names and passwords are hidden."""
    base = Path(root) / "etc/apt"
    files = [base / "sources.list"]
    try:
        files += sorted((base / "sources.list.d").iterdir())
    except OSError:
        pass
    found = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        shown = "/" + str(path.relative_to(root)) if str(root) != "/" else str(path)
        if path.suffix == ".sources":
            for block in re.split(r"\n\s*\n", text):
                fields, key = {}, ""
                for line in block.splitlines():
                    if line.startswith("#"):
                        continue
                    if line[:1].isspace() and key:
                        continue
                    key, _, value = line.partition(":")
                    key = key.strip().lower()
                    fields[key] = value.strip()
                if fields.get("uris"):
                    found.append({"file": shown, "uri": mask_credentials(fields["uris"]),
                                  "suite": fields.get("suites", ""),
                                  "signed_by": fields.get("signed-by", ""),
                                  "enabled": fields.get("enabled", "yes").lower() != "no"})
        elif path.suffix == ".list":
            for line in text.splitlines():
                match = re.match(r"^\s*deb\s+(?:\[([^\]]*)\]\s+)?(\S+)\s+(\S+)", line)
                if match:
                    key = re.search(r"signed-by=(\S+)", match.group(1) or "")
                    found.append({"file": shown, "uri": mask_credentials(match.group(2)),
                                  "suite": match.group(3), "signed_by": key.group(1) if key else "",
                                  "enabled": True})
    return found


def unreferenced_keys(sources, root="/"):
    """Keys of /etc/apt/keyrings that no source names, and the sources that name no key.

    APT reads /etc/apt/keyrings only through signed-by: such a key verifies
    nothing, and the source it was meant for may already fail (NO_PUBKEY).
    """
    folder = Path(root) / "etc/apt/keyrings"
    try:
        keys = sorted(item.name for item in folder.iterdir() if item.is_file())
    except OSError:
        return {"keys": [], "sources": []}
    named = {os.path.basename(item["signed_by"]) for item in sources if item.get("signed_by")}
    keys = [name for name in keys if name not in named]
    unsigned = sorted({item["file"] for item in sources if item.get("enabled") and not item.get("signed_by")
                       and not re.search(r"(?:ubuntu\.com|linuxmint\.com|/ubuntu|/linuxmint)\b", item["uri"])})
    return {"keys": keys, "sources": unsigned if keys else []}


def initial_packages(path=INITIAL_STATUS):
    """Names installed by the installer, or None when its record is absent."""
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as stream:
            names = {line[9:].strip() for line in stream if line.startswith("Package: ")}
    except (OSError, EOFError):
        return None
    return names or None


def capture(manual=None):
    """Describe the APT state needed to reinstall the user's own software.

    manual avoids a second `apt-mark showmanual` when the caller has it already.
    """
    native = (_run(["dpkg", "--print-architecture"], 15) or "").strip()
    query = "".join("${%s}\x01" % field for field in _FIELDS) + "\x02"
    listing = _run(["dpkg-query", "-W", "-f", query], 60)
    if manual is None:
        manual = (_run(["apt-mark", "showmanual"], 90) or "").split()
    foreign = (_run(["dpkg", "--print-foreign-architectures"], 15) or "").split()
    profile = {"available": listing is not None and bool(manual), "architecture": native,
               "foreign_architectures": foreign, "holds": [], "sources": read_sources(),
               "added": [], "dependencies": [], "kernels": [], "mint_base": [],
               "local_debs": [], "base_source": "", "origins_known": False}
    profile["unreferenced_keys"] = unreferenced_keys(profile["sources"])
    if not profile["available"]:
        return profile
    packages = installed_packages(listing, native)
    profile["holds"] = sorted(name for name, item in packages.items() if item["held"])
    names = [name for name in dict.fromkeys(manual) if not (is_kernel_package(name) or KERNEL_META.match(name))]
    origins = package_origins(names)
    distribution = distribution_sources()
    profile["origins_known"] = bool(origins) and bool(distribution)

    def origin_of(name):
        return origins.get(name) or origins.get(name.split(":", 1)[0])

    # Without both answers nothing can be told apart: priorities are used as before.
    foreign = ({name for name in names if origin_kind(origin_of(name), distribution) != "distribution"}
               if profile["origins_known"] else set())
    split = split_packages(manual, packages, initial_packages(), foreign)

    def row(name):
        origin = origin_of(name)
        repositories = (origin["installed_from"] or origin["offered_by"]) if origin else []
        version = packages.get(name, {}).get("version", "")
        same = bool(origin and origin["installed_from"])
        best = newest(origin.get("repository_versions", [])) if origin and not same else ""
        return {
            "name": name, "version": version,
            "origin": repositories[0] if repositories else "",
            # The installed version itself, not only another one, is on offer.
            "same_version_available": same,
            "local_deb": bool(origin) and not repositories,
            # A version from the publisher's site, newer than anything the repositories offer.
            "repository_version": best,
            "newer_than_repository": bool(best and version and newer(version, best)),
            "homepage": packages.get(name, {}).get("homepage", ""),
        }

    split["added"] = [row(name) for name in split["added"]]
    others = [row(name) for name in split["dependencies"]]
    profile["local_debs"] = [item for item in split["added"] + others if item["local_deb"]]
    profile.update(split)
    return profile


def annotate_catalog(catalog, profile):
    """Give each APT entry of the software catalogue the status its origin really allows."""
    if not profile.get("available"):
        return catalog
    rows = {item["name"]: item for item in profile.get("added", [])}
    dependencies = set(profile.get("dependencies", []))
    kernels = set(profile.get("kernels", []))
    local = {item["name"] for item in profile.get("local_debs", [])}
    base = set(profile.get("mint_base", []))
    for item in catalog.get("items", []):
        if item.get("installer_kind") != "apt":
            continue
        name = str(item.get("name", ""))
        row = rows.get(name)
        if name in local:
            item.update(status="installed from a .deb file, without a repository: to be downloaded from the publisher",
                        confidence="low", repository="")
        elif name in kernels:
            item.update(status="kernel of the old computer: do not install again", confidence="high")
        elif row and profile.get("origins_known") and newer_than_repository(row):
            item.update(status=newer_than_repository(row), confidence="low", repository=row["origin"])
        elif row and profile.get("origins_known") and not row["same_version_available"]:
            item.update(status="installed version absent from the repository: the version of the repository will be installed",
                        confidence="medium", repository=row["origin"])
        elif row:
            item.update(status="added software, installed again from its repository (apt-added.txt)",
                        confidence="high" if profile.get("origins_known") else "medium", repository=row["origin"])
        elif name in dependencies:
            item.update(status="comes back with an added program (apt-added-dependencies.txt)", confidence="high")
        elif name in base:
            item.update(status="base package of the distribution", confidence="high")
        else:
            item.update(status="part of the distribution, installed again with the system", confidence="high")
    return catalog
