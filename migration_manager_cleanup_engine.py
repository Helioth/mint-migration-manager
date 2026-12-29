"""Cleanup engine of Mint Migration Manager.

Two steps: analyse() measures without changing anything, run_cleanup() handles only
the chosen lines. BleachBit is started with --preset: each identity (user,
administrator) keeps its own choices, which MMM never changes. MMM only checks that
they erase nothing important in Google Chrome. A single administrator
authorisation, at the time of the cleanup.
"""
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import bleachbit_preset
import cleanup_targets
import kernel_leftovers
from engine import human_bytes

SYSTEM_PYTHON = "/usr/bin/python3"
PROCESS_TIMEOUT_SECONDS = 1800
# The administrator helper itself limits each of its three tasks.
ADMIN_TIMEOUT_SECONDS = 3 * PROCESS_TIMEOUT_SECONDS + 600
FLATPAK_SYSTEM_REPO = Path("/var/lib/flatpak")

DONE, CANCELLED, FAILED, SKIPPED = "done", "cancelled", "failed", "skipped"
COMPLETE_TITLE = "Cleanup finished"

BLEACHBIT_USER = "bleachbit-user"
BLEACHBIT_ADMIN = "bleachbit-admin"
FLATPAK_SYSTEM = "flatpak-system"
FLATPAK_USER = "flatpak-user"
KERNELS = "kernels"
ADMIN_TASKS = {BLEACHBIT_ADMIN: "bleachbit", FLATPAK_SYSTEM: "flatpak", KERNELS: "kernels"}
LABELS = {
    BLEACHBIT_USER: "BleachBit (user)",
    BLEACHBIT_ADMIN: "BleachBit (administrator)",
    FLATPAK_SYSTEM: "System Flatpak: unused components",
    FLATPAK_USER: "User Flatpak: unused components",
    KERNELS: "Headers and tools of old kernels",
    **{target.identity: target.label for target in cleanup_targets.TARGETS},
}

_SIZE = r"([0-9]+(?:[.,][0-9]+)?)\s*(B|kB|KiB|MB|MiB|GB|GiB|TB|TiB)\b"
_RECOVERED_RE = re.compile(r"Disk space recovered:\s*" + _SIZE, re.IGNORECASE)
_PREVIEW_RE = re.compile(r"Disk space to be recovered:\s*" + _SIZE, re.IGNORECASE)
_PREVIEW_FILES_RE = re.compile(r"Files to be deleted:\s*([0-9]+)")
_PREVIEW_LINE_RE = re.compile(r"^(?:Delete|Truncate|Clean|Vacuum)\s+" + _SIZE + r"\s+(/.*)$", re.MULTILINE)
_RUNNING_RE = re.compile(r"^(.+?) cannot be cleaned because it is currently running", re.MULTILINE)
_FACTORS = {
    "b": 1, "kb": 1000, "kib": 1024, "mb": 1000 ** 2, "mib": 1024 ** 2,
    "gb": 1000 ** 3, "gib": 1024 ** 3, "tb": 1000 ** 4, "tib": 1024 ** 4,
}


def _files(count):
    return f"{count:,} file{'s' if count != 1 else ''}"


def _amount(number, unit):
    return int(float(number.replace(",", ".")) * _FACTORS[unit.lower()])


def parse_recovered_bytes(output):
    """Return the size really recovered, according to the summary of BleachBit."""
    match = _RECOVERED_RE.search(str(output or ""))
    return _amount(*match.groups()) if match else None


def parse_preview(output):
    """(bytes, files) announced by `bleachbit --preview`, or None."""
    text = str(output or "")
    size, files = _PREVIEW_RE.search(text), _PREVIEW_FILES_RE.search(text)
    return (_amount(*size.groups()), int(files.group(1)) if files else 0) if size else None


def skipped_applications(output):
    """Applications that BleachBit left aside because they were open."""
    return list(dict.fromkeys(name.strip() for name in _RUNNING_RE.findall(str(output or ""))))


def preview_summary(output, home, limit=40):
    """Group the thousands of lines of the preview by folder, the biggest first."""
    totals = {}
    prefix = str(home).rstrip("/") + "/"
    for number, unit, path in _PREVIEW_LINE_RE.findall(str(output or "")):
        inside = path.startswith(prefix)
        parts = [part for part in (path[len(prefix):] if inside else path).split("/") if part][:-1]
        key = ("~/" if inside else "/") + "/".join(parts[:3])
        entry = totals.setdefault(key, [0, 0])
        entry[0] += _amount(number, unit)
        entry[1] += 1
    rows = sorted(totals.items(), key=lambda item: (-item[1][0], item[0]))
    text = [f"{human_bytes(size):>10}  {count:>6} file{'s' if count != 1 else ' '}  {key}" for key, (size, count) in rows[:limit]]
    if len(rows) > limit:
        text.append(f"… and {len(rows) - limit} other folders, "
                    f"{human_bytes(sum(size for _key, (size, _count) in rows[limit:]))}")
    return "\n".join(text)


# ------------------------------------------------------------------ processes

def _command(bleachbit, preview=False):
    """BleachBit with the saved preset: the preview and the cleanup read the same boxes."""
    return [bleachbit, *bleachbit_preset.cli_arguments(preview)]


def _start_command(command, separate_errors=False, cwd=None):
    """separate_errors: BleachBit's messages kept out of the preview, which is read line by line.

    cwd: the folder BleachBit starts in. The user's line always starts in the
    home, the folder against which its relative paths were checked.
    """
    env = os.environ.copy()
    env.update({"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})
    # Bytes: text mode would also cut lines at a carriage return, which a file name may hold.
    return subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if separate_errors else subprocess.STDOUT,
        env=env, close_fds=True, cwd=None if cwd is None else str(cwd),
    )


def _decoded(data):
    """Output as text, split later on line feeds only; a byte that is not UTF-8 is kept (surrogateescape)."""
    if isinstance(data, bytes):
        return data.decode("utf-8", "surrogateescape")
    return data or ""


def _display(text):
    """Text safe to show in the window: a byte that is not UTF-8 becomes �."""
    return str(text).encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _version_text(binary, home=None):
    """`bleachbit --version`, or "" when it cannot be read. Started in the home, as the preview."""
    try:
        done = subprocess.run([binary, "--version"], cwd=home, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, errors="replace", timeout=60, check=False,
                              env={**os.environ, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout or ""


class _Reader:
    """Read the output of a process from the start, otherwise it would block while waiting."""

    def __init__(self, process, timeout):
        self.process, self.timeout = process, timeout
        self.output, self.errors, self.returncode, self.timed_out = "", "", None, False
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self):
        try:
            output, errors = self.process.communicate()
            self.output, self.errors = _decoded(output), _display(_decoded(errors))
        except (OSError, ValueError) as exc:
            self.output = str(exc)
        self.returncode = self.process.returncode

    def wait(self):
        self._thread.join(self.timeout)
        if self._thread.is_alive():
            self.timed_out = True
            for stop in (self.process.terminate, self.process.kill):
                try:
                    stop()
                except PermissionError:
                    break  # a process of the administrator cannot be stopped from here
                except OSError:
                    pass
                self._thread.join(10)
                if not self._thread.is_alive():
                    break
        return self


def _row(identity, status, amount=0, detail="", returncode=0):
    return {"id": identity, "label": LABELS[identity], "status": status, "bytes": int(amount or 0),
            "detail": str(detail or ""), "returncode": returncode}


# ------------------------------------------------------------------- analysis

def _item(identity, amount=None, detail="", blocked="", ticked=True, **extra):
    """One line of the table. bytes None: “known after the cleanup”."""
    return {"id": identity, "label": LABELS[identity], "bytes": amount, "detail": detail, "blocked": blocked,
            "ticked": bool(ticked and not blocked), "admin": identity in ADMIN_TASKS, "overlap": 0,
            "paths": [], "text": "", **extra}


def _analyse_user_bleachbit(home, processes):
    """The user line, with the applications to close and what the preset erases on purpose."""
    binary = shutil.which("bleachbit")
    if not binary:
        return _item(BLEACHBIT_USER, blocked="BleachBit is not installed as a package on this computer. "
                                             + bleachbit_preset.INSTALL_ADVICE), "", [], []
    older = bleachbit_preset.version_problem(_version_text(binary, home))
    if older:
        return _item(BLEACHBIT_USER, blocked=older), "", [], []
    preset = bleachbit_preset.read_preset(home)
    cleaners = bleachbit_preset.load_cleaners(home)
    allowed, reason = bleachbit_preset.verify(preset, home, cleaners)
    if not allowed:
        return _item(BLEACHBIT_USER, blocked=reason), "", [], []
    running = bleachbit_preset.running_applications(preset, home, processes, cleaners)
    choices = bleachbit_preset.sensitive_choices(preset, cleaners)
    try:
        reader = _preview(binary, home)
    except OSError as exc:
        return _item(BLEACHBIT_USER, blocked=f"BleachBit preview impossible: {exc}"), "", running, choices
    found = parse_preview(reader.output)
    if reader.timed_out or reader.returncode or found is None:
        why = ("The preview of BleachBit failed (code %s): nothing was started." % reader.returncode
               if reader.timed_out or reader.returncode else
               bleachbit_preset.language_problem(preset) or
               "The preview of BleachBit is incomplete (no final summary): nothing was started. Run the analysis again.")
        return (_item(BLEACHBIT_USER, blocked=why, text=_display(reader.output + reader.errors)[-4000:]),
                "", running, choices)
    # The decisive check: the files BleachBit itself lists, links resolved.
    allowed, reason = bleachbit_preset.preview_verdict(reader.output, home,
                                                       language=bleachbit_preset.language_problem(preset),
                                                       forced=preset.language)
    if not allowed:
        return _item(BLEACHBIT_USER, blocked=reason), "", running, choices
    detail = f"{found[1]:,} files, according to your boxes in BleachBit"
    return (_item(BLEACHBIT_USER, found[0], detail, preset=preset.digest,
                  text=_display(preview_summary(reader.output, home))), reader.output, running, choices)


def _preview(binary, home=None):
    """`bleachbit --preview --preset` from the home, its messages apart; nothing is deleted."""
    return _Reader(_start_command(_command(binary, preview=True), separate_errors=True,
                                  cwd=Path(home) if home else Path.home()), PROCESS_TIMEOUT_SECONDS).wait()


def _overlap(preview, home, items):
    """Space already counted by BleachBit, so that the total is not added twice."""
    paths = {path.rstrip("/") + "/": item for item in items for path in item["paths"]}
    if not paths:
        return
    for number, unit, path in _PREVIEW_LINE_RE.findall(preview):
        for prefix, item in paths.items():
            if path.startswith(prefix):
                item["overlap"] = min(item["bytes"] or 0, item["overlap"] + _amount(number, unit))
                break


def analyse(progress=None, home=None):
    """Measure everything that can be cleaned. Changes nothing, asks for no password."""
    report = progress or (lambda _message: None)
    context = cleanup_targets.Context(home)
    report("Reading the choices saved in BleachBit and its preview (nothing is deleted)…")
    user, preview, running, choices = _analyse_user_bleachbit(context.home, context.processes)
    items = [user]

    no_pkexec = "" if shutil.which("pkexec") else "Administrator authorisation impossible: pkexec was not found."
    if shutil.which("bleachbit"):
        items.append(_item(BLEACHBIT_ADMIN, detail="Size known after the authorisation; follows the boxes of the root profile",
                           blocked=no_pkexec))
    report("Looking for the leftovers of old kernels…")
    try:
        details = {}
        packages = kernel_leftovers.find(details=details)
        if packages:
            items.append(_item(
                KERNELS, sum(packages.values()), details["summary"], no_pkexec, packages=sorted(packages),
                summary=details["summary"],
                text=details["detail"] + "\n\nPackages:\n" + "\n".join(sorted(packages))))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        items.append(_item(KERNELS, blocked=f"Check impossible: {exc}."))
    flatpak = shutil.which("flatpak")
    if flatpak and FLATPAK_SYSTEM_REPO.is_dir():
        items.append(_item(FLATPAK_SYSTEM, detail="Size known after the cleanup; no application data",
                           blocked=no_pkexec))
    if flatpak and (context.home / ".local/share/flatpak/runtime").is_dir():
        items.append(_item(FLATPAK_USER, detail="Size known after the cleanup; no application data"))

    report("Measuring the other caches…")
    for target in cleanup_targets.TARGETS:
        found = cleanup_targets.examine(target, context)
        if not (found["files"] or found["blocked"] or found["error"]):
            continue
        detail = "; ".join(part for part in (target.detail, found["note"]) if part)
        items.append(_item(
            target.identity, found["bytes"], detail or _files(found["files"]),
            found["blocked"] or found["error"], target.ticked, paths=found["paths"],
            text="\n".join(path.replace(str(context.home), "~", 1) for path in found["paths"])))
    _overlap(preview, context.home, [item for item in items if item["paths"]])
    return {"items": items, "running": running, "choices": choices}


def selection_total(items, chosen):
    """(known bytes, some sizes remain unknown) for the ticked lines."""
    chosen = set(chosen)
    picked = [item for item in items if item["id"] in chosen]
    with_bleachbit = BLEACHBIT_USER in chosen
    total = sum((item["bytes"] or 0) - (item["overlap"] if with_bleachbit else 0) for item in picked)
    return total, any(item["bytes"] is None for item in picked)


# -------------------------------------------------------------------- cleanup

def _admin_command(tasks, packages=()):
    """No program and no path comes from the user: the helper knows its own."""
    helper = Path(__file__).with_name("privileged_cleanup.py")
    command = [shutil.which("pkexec"), SYSTEM_PYTHON, "-I", "-B", str(helper), "--tasks", ",".join(tasks)]
    return command + (["--kernel-packages", ",".join(packages)] if packages else [])


def _collect_admin(reader, identities):
    """One state for each administrator task, from the return code and not from the text."""
    def everywhere(status, detail):
        return [_row(identity, status, 0, detail, reader.returncode) for identity in identities]

    if reader.timed_out:
        return everywhere(FAILED, "Time limit exceeded; the result of the administrator part is unknown.")
    payload = None
    if reader.returncode == 0:
        try:
            payload = json.loads(reader.output)
        except (TypeError, ValueError):
            pass
    if not isinstance(payload, dict):
        said = _display(reader.output or "").strip()[-1200:]
        if reader.returncode == 126:
            return everywhere(CANCELLED, "Administrator authorisation cancelled: nothing was cleaned on the system side.")
        if reader.returncode == 127:
            return everywhere(FAILED, "Administrator authorisation refused or impossible: "
                                      "nothing was cleaned on the system side.")
        return everywhere(FAILED, "The administrator helper stopped (code %s): system cleanup not confirmed."
                          % reader.returncode + (f"\n{said}" if said else ""))
    rows = []
    for identity in identities:
        found = payload.get(ADMIN_TASKS[identity])
        if not isinstance(found, dict):
            rows.append(_row(identity, FAILED, 0, "No answer from the administrator helper.", None))
            continue
        output = _display(found.get("output", "")).strip()
        returncode = found.get("returncode")
        if identity == BLEACHBIT_ADMIN:
            amount = parse_recovered_bytes(output) or 0
        else:
            amount = found.get("bytes", 0)
        status = SKIPPED if found.get("skipped") else DONE if returncode == 0 else FAILED
        row = _row(identity, status, amount, output[-2200:] or "Nothing to delete.", returncode)
        row["running"] = skipped_applications(output) if identity == BLEACHBIT_ADMIN else []
        rows.append(row)
    return rows


def _collect_bleachbit(reader):
    output = _display(reader.output or "").strip()
    recovered = parse_recovered_bytes(output)
    if reader.timed_out:
        row = _row(BLEACHBIT_USER, FAILED, 0, "Time limit exceeded; BleachBit was stopped.", None)
    elif reader.returncode:
        row = _row(BLEACHBIT_USER, FAILED, recovered,
                   "BleachBit returned the code %s.\n" % reader.returncode
                   + (output[-2200:] or "No detail given."), reader.returncode)
    elif recovered is None:
        row = _row(BLEACHBIT_USER, FAILED, 0,
                   "BleachBit gave no summary: result not confirmed.\n" + output[-2200:], reader.returncode)
    else:
        row = _row(BLEACHBIT_USER, DONE, recovered, output[-2200:], reader.returncode)
    row["running"] = skipped_applications(output)
    return row


def _clean_flatpak_user(home):
    """Remove only the unused Flatpak components, never the data of the applications."""
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return _row(FLATPAK_USER, SKIPPED, 0, "Flatpak is not installed.", None)
    context = cleanup_targets.Context(home)
    repo = context.home / ".local/share/flatpak"

    def measure():
        try:
            return cleanup_targets.sweep(context.home, repo, True, False).bytes
        except OSError:
            return 0

    before = measure()
    try:
        done = subprocess.run(
            [flatpak, "uninstall", "--user", "--unused", "--assumeyes", "--noninteractive"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", env={**os.environ, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
            timeout=PROCESS_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return _row(FLATPAK_USER, FAILED, 0, exc, None)
    return _row(FLATPAK_USER, FAILED if done.returncode else DONE, max(0, before - measure()),
                (done.stdout or "").strip()[-2200:] or "Nothing to delete.", done.returncode)


def _clean_target(target, context, only=None):
    found = cleanup_targets.examine(target, context, delete=True, only=only)
    if found["blocked"]:
        return _row(target.identity, SKIPPED, 0, found["blocked"], None)
    detail = f"{_files(found['files'])} deleted"
    if found["note"]:
        detail += "; " + found["note"]
    if found["problems"]:
        shown = [f"{path.replace(str(context.home), '~', 1)} ({reason})" for path, reason in found["problems"][:5]]
        detail += f"; {len(found['problems'])} item{'s' if len(found['problems']) != 1 else ''} left: " + ", ".join(shown)
    if found["error"]:
        return _row(target.identity, FAILED, found["bytes"], found["error"] + "; " + detail, 1)
    return _row(target.identity, DONE, found["bytes"], detail)


def clean_custom_caches(home=None, now=None, selection=None):
    """Clean the targets of MMM itself (those ticked by default, unless told otherwise)."""
    context = cleanup_targets.Context(home, now)
    rows = [_clean_target(target, context) for target in cleanup_targets.TARGETS
            if (target.ticked if selection is None else target.identity in selection)]
    return {"bytes": sum(row["bytes"] for row in rows), "details": rows,
            "errors": [f"{row['label']}: {row['detail']}" for row in rows if row["status"] == FAILED]}


def default_selection():
    """Every line ticked by default, for a caller that made no analysis."""
    return [BLEACHBIT_USER, *ADMIN_TASKS, FLATPAK_USER,
            *(target.identity for target in cleanup_targets.TARGETS if target.ticked)]


def run_cleanup(progress=None, home=None, selection=None, analysis=None):
    """Clean the chosen lines; a single elevation for the system tasks.

    analysis is the result shown to the user: if the boxes of BleachBit have
    changed since, BleachBit is not started, and nothing more than what was
    displayed is deleted.
    """
    report = progress or (lambda _message: None)
    chosen = list(dict.fromkeys(default_selection() if selection is None else selection))
    shown = {item["id"]: item for item in (analysis or {}).get("items", [])}
    context = cleanup_targets.Context(home)
    rows = {}

    admin = [identity for identity in ADMIN_TASKS if identity in chosen]
    packages = shown.get(KERNELS, {}).get("packages", [])
    if KERNELS in admin and not packages:
        try:
            packages = sorted(kernel_leftovers.find()) if analysis is None else []
        except (OSError, RuntimeError, subprocess.SubprocessError):
            packages = []
        if not packages:
            admin.remove(KERNELS)
            rows[KERNELS] = _row(KERNELS, SKIPPED, 0, "No leftover of an old kernel.", None)
    admin_reader = None
    if admin and shutil.which("pkexec"):
        report("Single request for the administrator authorisation (PolicyKit)…")
        try:
            admin_reader = _Reader(_start_command(_admin_command(
                [ADMIN_TASKS[identity] for identity in admin], packages if KERNELS in admin else ())),
                ADMIN_TIMEOUT_SECONDS)
        except OSError as exc:
            rows.update({identity: _row(identity, FAILED, 0, exc, None) for identity in admin})
    elif admin:
        rows.update({identity: _row(identity, FAILED, 0, "pkexec was not found.", None) for identity in admin})

    user_reader = None
    if BLEACHBIT_USER in chosen:
        binary = shutil.which("bleachbit")
        preset = bleachbit_preset.read_preset(context.home)
        # Checked again now: the boxes, or BleachBit itself, may have changed since the analysis.
        allowed, reason = bleachbit_preset.verify(preset, context.home)
        older = bleachbit_preset.version_problem(_version_text(binary, context.home)) if binary else ""
        if older:
            allowed, reason = False, older
        expected = shown.get(BLEACHBIT_USER, {}).get("preset")
        if not binary:
            rows[BLEACHBIT_USER] = _row(BLEACHBIT_USER, FAILED, 0, "BleachBit was not found.", None)
        elif not allowed:
            rows[BLEACHBIT_USER] = _row(BLEACHBIT_USER, SKIPPED, 0, reason, None)
        elif expected and expected != preset.digest:
            rows[BLEACHBIT_USER] = _row(
                BLEACHBIT_USER, SKIPPED, 0, "The choices of BleachBit have changed since the analysis: run the analysis "
                "again to see what would be deleted.", None)
        else:
            # BleachBit's own list again, right before: a link may have appeared since the analysis.
            report("BleachBit (user): control preview (nothing is deleted)…")
            try:
                checked = _preview(binary, context.home)
                allowed, reason = (False, "The control preview of BleachBit failed (code %s): nothing was "
                                   "started." % checked.returncode) if checked.timed_out or checked.returncode \
                    else bleachbit_preset.preview_verdict(checked.output, context.home,
                                                          language=bleachbit_preset.language_problem(preset),
                                                          forced=preset.language)
            except OSError as exc:
                allowed, reason = False, f"Control preview of BleachBit impossible: {exc}"
            if not allowed:
                rows[BLEACHBIT_USER] = _row(BLEACHBIT_USER, SKIPPED, 0, reason, None)
            else:
                report("BleachBit (user) in progress…")
                try:
                    user_reader = _Reader(_start_command(_command(binary), cwd=context.home),
                                          PROCESS_TIMEOUT_SECONDS)
                except OSError as exc:
                    rows[BLEACHBIT_USER] = _row(BLEACHBIT_USER, FAILED, 0, exc, None)
    if user_reader:
        rows[BLEACHBIT_USER] = _collect_bleachbit(user_reader.wait())

    if FLATPAK_USER in chosen and (analysis is not None or (context.home / ".local/share/flatpak/runtime").is_dir()):
        report("Flatpak: removing the unused components of the user…")
        rows[FLATPAK_USER] = _clean_flatpak_user(context.home)
    for target in cleanup_targets.TARGETS:
        if target.identity in chosen:
            report(f"{target.label}…")
            only = shown[target.identity]["paths"] if target.identity in shown else None
            rows[target.identity] = _clean_target(target, context, only)

    if admin_reader:
        report("Waiting for the administrator part…")
        rows.update({row["id"]: row for row in _collect_admin(admin_reader.wait(), admin)})

    ordered = [rows[identity] for identity in LABELS if identity in rows]
    states = {row["status"] for row in ordered}
    if CANCELLED in states:
        title = "Cleanup incomplete: administrator authorisation cancelled"
    elif FAILED in states:
        title = "Cleanup incomplete: one part failed"
    elif SKIPPED in states and DONE not in states:
        title = "Nothing was cleaned"
    elif any(row["status"] == SKIPPED and (row["id"] in shown or row["id"] in (BLEACHBIT_USER, BLEACHBIT_ADMIN))
             for row in ordered):
        title = "Cleanup incomplete: one part was skipped"
    else:
        title = COMPLETE_TITLE
    return {
        "rows": ordered,
        "total_bytes": sum(row["bytes"] for row in ordered),
        "title": title,
        "complete": title == COMPLETE_TITLE,
        "running": list(dict.fromkeys(name for row in ordered for name in row.get("running", []))),
        "errors": [f"{row['label']}: {row['detail']}" for row in ordered if row["status"] == FAILED],
        "privileged_authentications": 1 if admin_reader else 0,
    }
