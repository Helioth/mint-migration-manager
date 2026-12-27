#!/usr/bin/python3
"""Headers, tools and modules left behind by old kernels that are already removed.

The rule is narrow on purpose: only packages whose name carries an exact version
number, when no kernel of that version is installed. The running kernel, every
kernel still installed, and everything another installed package depends on are
excluded. The administrator helper computes this list again itself and asks apt
for a simulation just before it removes anything.
"""
from __future__ import annotations

import os
import re
import subprocess

APT_GET = "/usr/bin/apt-get"
DPKG_QUERY = "/usr/bin/dpkg-query"
CLEAN_ENVIRONMENT = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
                     "DEBIAN_FRONTEND": "noninteractive"}
APT_OPTIONS = ("-o", "APT::Get::AutomaticRemove=false", "-o", "APT::Get::Purge=false")

# linux-headers-6.8.0-45, linux-headers-6.8.0-45-generic, linux-hwe-6.17-tools-6.17.0-14…
LEFTOVER = re.compile(
    r"^linux-(?:hwe-\d+\.\d+-|lowlatency-hwe-\d+\.\d+-|lowlatency-)?"
    r"(?:headers|tools|cloud-tools|modules|modules-extra)-(?P<abi>\d+\.\d+\.\d+-\d+)(?:-[a-z][a-z0-9-]*)?$")
IMAGE = re.compile(r"^linux-image-(?:unsigned-)?(?P<abi>\d+\.\d+\.\d+-\d+)(?:-|$)")
ABI = re.compile(r"(\d+\.\d+\.\d+-\d+)")
PACKAGE_NAME = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")


def installed_packages(run=subprocess.run):
    """{name: {bytes, needs}} for every package dpkg still knows as present."""
    done = run([DPKG_QUERY, "-W", "-f",
                "${db:Status-Status}\t${Package}\t${Installed-Size}\t${Pre-Depends}, ${Depends}, ${Recommends}\n"],
               capture_output=True, text=True, errors="replace", timeout=60, check=False, env=CLEAN_ENVIRONMENT)
    if done.returncode:
        raise RuntimeError("the list of installed packages cannot be read")
    found = {}
    for line in done.stdout.splitlines():
        status, name, size, needs = (line.split("\t") + ["", "", "", ""])[:4]
        if status in ("", "not-installed", "config-files"):
            continue
        names = {re.split(r"[\s:(]", item.strip(), maxsplit=1)[0] for item in re.split(r"[,|]", needs)}
        entry = found.setdefault(name, {"bytes": 0, "needs": set()})
        entry["bytes"] += int(size) * 1024 if size.isdigit() else 0
        entry["needs"] |= names - {""}
    return found


def present_kernels(boot="/boot"):
    """Versions with a kernel image in /boot, whoever installed it."""
    found = set()
    try:
        found |= {match.group(1) for name in os.listdir(boot) if name.startswith("vmlinu")
                  for match in [ABI.search(name)] if match}
    except OSError:
        pass
    return found


def _version_key(abi):
    return tuple(int(part) for part in re.findall(r"\d+", abi))


def installed_kernels(packages, kernels=()):
    """Versions that have a kernel: installed linux-image packages and images in /boot."""
    found = set(kernels)
    found |= {match.group("abi") for name in packages for match in [IMAGE.match(name)] if match}
    return found


def describe(found, packages, running, kernels=()):
    """(short sentence for the table and the confirmation, full detail): what goes, what stays."""
    versions = sorted({match.group("abi") for name in found for match in [LEFTOVER.match(name)] if match},
                      key=_version_key)
    series = sorted({".".join(version.split(".")[:2]) for version in versions}, key=_version_key)
    current = ABI.search(str(running or ""))
    current = current.group(1) if current else ""
    kept = sorted(installed_kernels(packages, kernels) | ({current} if current else set()),
                  key=_version_key, reverse=True)
    plural = len(versions) != 1
    line = (f"{len(found)} package{'s' if len(found) != 1 else ''} of {len(versions)} old "
            f"kernel{'s' if plural else ''} ({', '.join(series)})")
    if kept and kept[0] == current:
        line += f"; kept: {current}, running and the most recent"
    else:
        line += "; kept: " + " and ".join(part for part in (
            f"{current}, running" if current else "", f"{kept[0]}, the most recent" if kept else "") if part)
    detail = (f"Versions removed: {', '.join(versions)}.\nKernels kept, with all their packages: {', '.join(kept)}"
              + (f" (running: {current})" if current else "") + ".")
    return line, detail


def leftovers(packages, running, kernels=()):
    """Names that can go: {name: bytes}. An unknown running kernel yields nothing."""
    match = ABI.search(str(running or ""))
    if not match:
        return {}
    kept = {match.group(1)} | installed_kernels(packages, kernels)
    chosen = {name for name in packages
              for found in [LEFTOVER.match(name)] if found and found.group("abi") not in kept}
    # Anything a remaining package needs stays, and so does what that one needs.
    while True:
        needed = {need for name, entry in packages.items() if name not in chosen for need in entry["needs"]}
        blocked = chosen & needed
        if not blocked:
            break
        chosen -= blocked
    return {name: packages[name]["bytes"] for name in sorted(chosen)}


def simulate(names, run=subprocess.run):
    """Ask apt what removing these packages would do. Raises unless it is exactly that."""
    names = sorted(names)
    if not names or not all(PACKAGE_NAME.match(name) and LEFTOVER.match(name) for name in names):
        raise RuntimeError("unexpected list of packages")
    done = run([APT_GET, "-s", *APT_OPTIONS, "remove", "--", *names],
               capture_output=True, text=True, errors="replace", timeout=300, check=False, env=CLEAN_ENVIRONMENT)
    if done.returncode:
        raise RuntimeError("the apt simulation failed: " + (done.stderr or done.stdout).strip()[-400:])
    removed, other = set(), set()
    for line in done.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[0] not in ("Remv", "Purg", "Inst", "Conf"):
            continue
        name = fields[1].split(":")[0]
        (removed if fields[0] == "Remv" else other).add(name)
    extra = (removed - set(names)) | other
    if extra:
        raise RuntimeError("apt would also touch other packages (" + ", ".join(sorted(extra)[:8])
                           + "): nothing was removed")
    return sorted(removed)


def find(run=subprocess.run, running=None, kernels=None, details=None):
    """Read-only list for this computer, already checked by an apt simulation.

    details, when given, receives “summary”: which versions go and which stay.
    """
    packages = installed_packages(run)
    running = running or os.uname().release
    kernels = present_kernels() if kernels is None else kernels
    found = leftovers(packages, running, kernels)
    if not found:
        return {}
    removable = simulate(found, run)
    result = {name: found[name] for name in removable}
    if details is not None:
        details["summary"], details["detail"] = describe(result, packages, running, kernels)
    return result


def remove(approved, run=subprocess.run, running=None, kernels=None):
    """Administrator side: remove what is both approved and still superfluous."""
    installed = installed_packages(run)
    found = leftovers(installed, running or os.uname().release,
                      present_kernels() if kernels is None else kernels)
    names = sorted(set(found) & set(approved))
    # Approved but no longer superfluous: either already gone (Update Manager,
    # apt autoremove run just before) or needed again by something installed.
    gone = sorted(name for name in set(approved) - set(found) if name not in installed)
    kept = sorted(set(approved) - set(found) - set(gone))
    notes = ([_plural(len(gone), "Already removed, no longer installed", "Already removed, no longer installed") + ": "
              + ", ".join(gone)] if gone else []) + \
            ([_plural(len(kept), "Kept, because it is needed again", "Kept, because they are needed again") + ": "
              + ", ".join(kept)] if kept else [])
    if not names:
        output = "\n".join(["No package removed."] + notes) if notes else "No package of an old kernel to remove."
        return {"returncode": 0, "output": output, "bytes": 0, "removed": []}
    names = simulate(names, run)
    done = run([APT_GET, "-y", "-q", *APT_OPTIONS, "remove", "--", *names],
               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
               text=True, errors="replace", timeout=1800, check=False, env=CLEAN_ENVIRONMENT)
    left = installed_packages(run)
    removed = [name for name in names if name not in left]
    output = f"{len(removed)} package(s) removed: " + ", ".join(removed) if removed else "No package removed."
    output = "\n".join([output] + notes)
    if done.returncode:
        output += "\n" + (done.stdout or "").strip()[-1500:]
    return {"returncode": done.returncode, "output": output,
            "bytes": sum(found[name] for name in removed), "removed": removed}


def _plural(count, one, many):
    return one if count == 1 else many
