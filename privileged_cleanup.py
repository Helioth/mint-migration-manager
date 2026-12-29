#!/usr/bin/python3
"""Administrator part of the cleanup. Started by pkexec only.

The arguments are not trusted: the possible tasks are fixed here, the programs
are those of /usr/bin, the list of packages is computed again, and the BleachBit
settings of root are checked just before they are used.
"""
import argparse
import json
import os
import pwd
import stat
import subprocess
import sys
from pathlib import Path

# Started with `python3 -I -B`: no module and no variable of the user.
sys.dont_write_bytecode = True
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import bleachbit_preset
import kernel_leftovers

TASKS = ("bleachbit", "flatpak", "kernels")
BLEACHBIT = "/usr/bin/bleachbit"
FLATPAK = "/usr/bin/flatpak"
FLATPAK_REPO = "/var/lib/flatpak"
TIMEOUT_SECONDS = 1800
# BleachBit always starts in "/": its relative paths are checked from there too.
WORKING_FOLDER = "/"


def administrator_home():
    return pwd.getpwuid(os.geteuid()).pw_dir


def environment():
    """Nothing is inherited, except who asked, that BleachBit uses to spot open applications."""
    caller = os.environ.get("PKEXEC_UID", "")
    return {**kernel_leftovers.CLEAN_ENVIRONMENT, "HOME": administrator_home(), "USER": "root", "LOGNAME": "root",
            **({"PKEXEC_UID": caller} if caller.isdigit() else {})}


def trusted_program(path):
    """The program itself, only if nobody but root can have written it."""
    real = os.path.realpath(path)
    try:
        info = os.stat(real)
        administrator = os.stat("/usr").st_uid
    except OSError:
        return ""
    if not stat.S_ISREG(info.st_mode) or info.st_uid != administrator or info.st_mode & 0o022:
        return ""
    return real


def run(command, separate_errors=False):
    """Output kept as written, split later on line feeds only: a carriage return or a byte that is not UTF-8
    stays inside its file name (surrogateescape; json.dumps escapes it, the window shows �)."""
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE if separate_errors else subprocess.STDOUT,
            stdin=subprocess.DEVNULL, timeout=TIMEOUT_SECONDS, env=environment(), cwd=WORKING_FOLDER, check=False,
        )
        output = (result.stdout or b"").decode("utf-8", "surrogateescape")
        return {"returncode": result.returncode, "output": output}
    except subprocess.TimeoutExpired:
        return {"returncode": None, "output": "Time limit exceeded; command stopped."}
    except OSError as exc:
        return {"returncode": None, "output": str(exc)}


def allocated_bytes(path):
    if not os.path.exists(path):
        return 0
    result = subprocess.run(
        ["/usr/bin/du", "-s", "-B1", "--", path], capture_output=True, text=True,
        timeout=TIMEOUT_SECONDS, check=True, env=environment(),
    )
    return int(result.stdout.split()[0])


def every_home():
    """Homes a path of the root profile could reach: every account, root included."""
    return bleachbit_preset.every_home()


def clean_bleachbit():
    program = trusted_program(BLEACHBIT)
    if not program:
        return {"returncode": None, "skipped": True,
                "output": "BleachBit was not found in /usr/bin. " + bleachbit_preset.INSTALL_ADVICE}
    older = bleachbit_preset.version_problem(run([program, "--version"], separate_errors=True)["output"],
                                             administrator=True)
    if older:
        return {"returncode": None, "output": older, "skipped": True}
    home = administrator_home()
    preset = bleachbit_preset.read_preset(home)
    allowed, reason = bleachbit_preset.verify(preset, home, homes=every_home(), environ=environment(),
                                              cwd=WORKING_FOLDER)
    if not allowed:
        return {"returncode": None, "output": reason, "skipped": True}
    # The decisive check: BleachBit's own list, as root, right before the cleaning.
    preview = run([program, *bleachbit_preset.cli_arguments(preview=True)], separate_errors=True)
    if preview["returncode"] != 0:
        return {"returncode": None, "skipped": True,
                "output": "The preview that checks BleachBit failed (code %s): nothing was started."
                          % preview["returncode"]}
    allowed, reason = bleachbit_preset.preview_verdict(
        preview["output"], home, homes=every_home(), environ=environment(), cwd=WORKING_FOLDER,
        language=bleachbit_preset.language_problem(preset, administrator=True), forced=preset.language)
    if not allowed:
        return {"returncode": None, "output": reason, "skipped": True}
    return run([program, *bleachbit_preset.cli_arguments()])


def clean_flatpak():
    program = trusted_program(FLATPAK)
    if not program or not os.path.isdir(FLATPAK_REPO):
        return {"returncode": 0, "output": "Flatpak or the system repository is absent; ignored.",
                "bytes": 0, "skipped": True}
    try:
        before = allocated_bytes(FLATPAK_REPO)
        result = run([program, "uninstall", "--system", "--unused", "--assumeyes", "--noninteractive"])
        return {**result, "bytes": max(0, before - allocated_bytes(FLATPAK_REPO))}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"returncode": None, "output": str(exc), "bytes": 0}


def clean_kernels(approved):
    try:
        return kernel_leftovers.remove(approved)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"returncode": None, "output": str(exc), "bytes": 0}


def main(arguments=None):
    parser = argparse.ArgumentParser(description="Administrator cleanup of Mint Migration Manager")
    parser.add_argument("--tasks", required=True)
    parser.add_argument("--kernel-packages", default="")
    options = parser.parse_args(arguments)
    if os.geteuid() != 0:
        parser.error("to be started by pkexec")
    tasks = options.tasks.split(",")
    packages = [name for name in options.kernel_packages.split(",") if name]
    if not set(tasks) <= set(TASKS) or not all(kernel_leftovers.LEFTOVER.match(name) for name in packages):
        parser.error("unknown task")
    results = {}
    if "bleachbit" in tasks:
        results["bleachbit"] = clean_bleachbit()
    if "flatpak" in tasks:
        results["flatpak"] = clean_flatpak()
    if "kernels" in tasks:
        results["kernels"] = clean_kernels(packages)
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
