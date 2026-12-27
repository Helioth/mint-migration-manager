"""Build the two restoration paths shipped with every migration package."""
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import subprocess

import restore_assistant
import restore_catalog
from version import APP_VERSION


# Shown when another account opens a package kept on a Linux disk (mode 0600).
# sudo chown only works where the package can be changed; on a read-only medium
# the package is copied to the home folder instead. Arguments: archive, package.
UNREADABLE_FUNCTION = r"""medium_read_only() {
  # The mount decides, not this account's rights: another account on a Linux disk can still use chown.
  local options
  if options="$(findmnt -n -o OPTIONS -T "$1" 2>/dev/null)"; then
    [[ ",$options," == *",ro,"* ]]; return
  fi
  python3 -c 'import os, sys; sys.exit(0 if os.statvfs(sys.argv[1]).f_flag & os.ST_RDONLY else 1)' "$1" 2>/dev/null
}
unreadable_text() {
  local owner name size quoted_archive quoted_package
  owner="$(id -u):$(id -g)"; printf -v name '%q' "$(basename -- "$2")"
  size="$(du -sh --apparent-size -- "$2" 2>/dev/null | cut -f1)"
  printf -v quoted_archive '%q' "$1"; printf -v quoted_package '%q' "$2"
  if ! medium_read_only "$2"; then
    echo "The archive cannot be read by this account: it belongs to the account that created it. Run this command, then start again:"
    echo "  sudo chown $owner $quoted_archive"
    echo "If the medium refuses this change (network share, disk formatted for Windows), copy the package to your home folder instead ($size):"
  else
    echo "The archive cannot be read by this account, and the medium is read-only: sudo chown would not work there. Copy the package to your home folder ($size):"
  fi
  echo "  sudo cp -r $quoted_package ~/ && sudo chown -R $owner ~/$name"
  echo "then start ~/$name/RESTORE.sh from this copy."
}
"""


# “sha256sum -c” only checks the lines it finds: a list cut at the end of a line, by an interrupted copy
# for instance, would pass without the archive, which comes last. Arguments: archive name, required files.
SUMS_FUNCTION = r"""sums_are_complete() {
  python3 - "$@" <<'PYSUMS'
import json, re, sys
archive, required = sys.argv[1], sys.argv[2:]
listed = {}
with open("SHA256SUMS.txt", encoding="utf-8") as stream:
    for line in stream:
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line.rstrip("\n"))
        if match:
            listed[match.group(2)] = match.group(1)
missing = [name for name in ["../" + archive, *required] if name not in listed]
if missing:
    sys.exit("The list SHA256SUMS.txt is incomplete, it lacks: " + ", ".join(missing))
with open("manifest-summary.json", encoding="utf-8") as stream:
    expected = str(json.load(stream).get("sha256", "")).lower()
if expected and expected != listed["../" + archive]:
    sys.exit("The archive is not the one described by manifest-summary.json.")
PYSUMS
}
"""


def menu_script() -> str:
    """The only new-package restoration path is ChatGPT/Remote Desktop."""
    script = r"""#!/usr/bin/env bash
set -Eeuo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
INFO_DIR="$PACKAGE_DIR/RESTORE-INFO"
[[ -d "$INFO_DIR" && ! -L "$INFO_DIR" ]] || { echo "RESTORE-INFO missing or invalid." >&2; exit 2; }
cd "$INFO_DIR"

@UNREADABLE_FUNCTION@
@SUMS_FUNCTION@
show_error() {
  if command -v zenity >/dev/null 2>&1 && [[ -n "@DISPLAY@" || -n "@WAYLAND@" ]]; then
    zenity --error --title="Mint Migration Manager" --width=540 --text="$1" 2>/dev/null || true
  else printf 'ERROR: %s\n' "$1" >&2; fi
}
show_info() {
  if command -v zenity >/dev/null 2>&1 && [[ -n "@DISPLAY@" || -n "@WAYLAND@" ]]; then
    zenity --info --title="Mint Migration Manager" --width=620 --text="$1" 2>/dev/null || true
  else printf '%s\n\n' "$1"; fi
}
open_document() {
  local file="$1"
  if command -v xdg-open >/dev/null 2>&1; then xdg-open "$INFO_DIR/$file" >/dev/null 2>&1 &
  else show_info "Open this document: $INFO_DIR/$file"; fi
}
launch_terminal() {
  local script="$1" title="$2" command_line
  command_line="bash $(printf '%q' "$INFO_DIR/$script"); rc=\$?; echo; printf 'Finished (code %s)\n' "\$rc"; read -r -p 'Press Enter to close...' _"
  if [[ ( -t 0 && -t 1 ) || ( -z "@DISPLAY@" && -z "@WAYLAND@" ) ]]; then
    exec bash "$INFO_DIR/$script"
  elif command -v gnome-terminal >/dev/null 2>&1; then
    gnome-terminal --title="$title" -- bash -lc "$command_line" >/dev/null 2>&1 &
  elif command -v mate-terminal >/dev/null 2>&1; then
    mate-terminal --title="$title" -- bash -lc "$command_line" >/dev/null 2>&1 &
  elif command -v xfce4-terminal >/dev/null 2>&1; then
    xfce4-terminal --title="$title" -- bash -lc "$command_line" >/dev/null 2>&1 &
  elif command -v x-terminal-emulator >/dev/null 2>&1; then
    x-terminal-emulator -e bash -lc "$command_line" >/dev/null 2>&1 &
  else
    show_error "No graphical terminal available. Run bash RESTORE-INFO/$script from a terminal."
    return 1
  fi
  show_info "A terminal window was opened. Keep it open until the end."
}
required_files=(
  "RESTORE-CHATGPT.sh" "RESTORE-PREFLIGHT.py" "RESTORE-GUIDE.md"
  "CHATGPT-RESTORE-PROMPT.md" "RESTORE-CATALOG.json" "RESTORE-CATALOG.md"
  "SOFTWARE-CATALOG.md" "DESKTOP-COMMANDER-SETUP.md"
  "DESKTOP-COMMANDER-SETUP-PROMPT.md" "manifest-summary.json"
  "COPY_WARNINGS.json" "NOT-INCLUDED.md" "README.txt"
)
for required in "@REQUIRED_FILES@"; do
  [[ -f "$INFO_DIR/$required" && ! -L "$INFO_DIR/$required" ]] || {
    show_error "File missing or symbolic link refused: RESTORE-INFO/$required"; exit 2;
  }
done
[[ -f "$INFO_DIR/SHA256SUMS.txt" && ! -L "$INFO_DIR/SHA256SUMS.txt" ]] || {
  show_error "SHA256SUMS.txt is missing."; exit 2;
}
shopt -s nullglob
archives=("$PACKAGE_DIR"/mint-migration.tar.zst "$PACKAGE_DIR"/mint-migration.tar.xz)
valid=()
for item in "@ARCHIVES@"; do [[ -f "$item" && ! -L "$item" ]] && valid+=("$item"); done
[[ "@VALID_COUNT@" -eq 1 ]] || { show_error "Exactly one .tar.zst or .tar.xz archive is needed."; exit 2; }
if [[ ! -r "@FIRST_ARCHIVE@" ]]; then
  show_error "$(unreadable_text "@FIRST_ARCHIVE@" "$PACKAGE_DIR")"; exit 2
fi
if ! sha256sum --strict -c SHA256SUMS.txt; then
  show_error "The SHA-256 check failed: the package is damaged or incomplete. Do not use it, take another copy."; exit 3
fi
if ! SUMS_PROBLEM="$(sums_are_complete "$(basename -- "@FIRST_ARCHIVE@")" "../RESTORE.sh" "@REQUIRED_FILES@" 2>&1)"; then
  show_error "The package is damaged or incomplete. Do not use it, take another copy. $SUMS_PROBLEM"; exit 3
fi
SUMMARY="$INFO_DIR/manifest-summary.json"
SOURCE_INFO="$(python3 - "$SUMMARY" <<'PYINFO'
import json,sys
sys.stdout.reconfigure(errors="backslashreplace")
d=json.load(open(sys.argv[1],encoding="utf-8"))
print("{} data items; source {}; archive {}.".format(
    d.get("source_files",0),d.get("source_size_human","unknown"),
    d.get("archive_size_human","unknown")))
lost=[item for item in d.get("essential_failures") or [] if isinstance(item,dict)]
if lost:
    print("\nIMPORTANT: {} chosen item(s) missing or damaged in this package:".format(len(lost)))
    for item in lost[:8]:
        print("- {}: {}".format(item.get("what",""),item.get("error","")))
    if len(lost)>8:
        print("- and {} more".format(len(lost)-8))
    print("Keep the old computer. Complete list in NOT-INCLUDED.md.")
PYINFO
)"
WARNING_INFO="$(python3 - "$INFO_DIR/COPY_WARNINGS.json" <<'PYCOPY'
import json,sys
try:
    with open(sys.argv[1],encoding="utf-8") as stream:
        data=json.load(stream)
    warnings=data if isinstance(data,list) else data.get("warnings",[])
    if not isinstance(warnings,list):
        raise ValueError("unexpected format")
    overlay=sum(
        1 for item in warnings
        if isinstance(item,dict) and "trusted.overlay." in str(item.get("error",""))
    )
    print("Copy warnings: {}.".format(len(warnings)))
    if overlay:
        print("WARNING: {} trusted.overlay.* attribute(s) not kept; do not restore Waydroid as a whole. Prefer a clean Waydroid installation and check the useful data separately.".format(overlay))
    elif warnings:
        print("Read COPY_WARNINGS.json and RESTORE-GUIDE.md before restoring the categories concerned.")
except Exception:
    print("The copy warnings cannot be checked automatically; read COPY_WARNINGS.json before any restoration.")
PYCOPY
)"
WELCOME="Welcome to Mint Migration Manager @VERSION@.

$SOURCE_INFO

$WARNING_INFO

This migration does not restore an image of the system. It installs the software again, rebuilds the compatible settings of the desktop and transfers only the selected data folders.

Reconstruction with ChatGPT and Remote Desktop Commander: this is the only restore method. The new computer is diagnosed before anything is written.

The package is NOT ENCRYPTED. Protect the medium and do not share the secrets it may contain."
show_info "$WELCOME"

while true; do
  if command -v zenity >/dev/null 2>&1 && [[ -n "@DISPLAY@" || -n "@WAYLAND@" ]]; then
    choice="$(zenity --list --radiolist --title="Mint Migration Manager — reconstruction" \
      --text="Choose an action. The reconstruction asks for a confirmation before each batch of writes." \
      --width=760 --height=450 --column="Choose" --column="ID" --column="Action" --column="Description" \
      TRUE "rebuild" "Reconstruction with ChatGPT and Remote Desktop Commander" "Install again, configure again and transfer selectively" \
      FALSE "guide" "Read the guide" "Steps and precautions" \
      FALSE "data" "See the data" "Folders really archived" \
      FALSE "missing" "What is not in the package" "Paths, sizes and reasons" \
      FALSE "software" "See the software" "Sources, versions and installation links" \
      FALSE "desktop" "Prepare Remote Desktop Commander" "Connection and pairing" \
      FALSE "verify" "Check the integrity again" "SHA-256 check" \
      FALSE "quit" "Quit" "Restore nothing" --hide-column=2 --print-column=2 2>/dev/null)" || exit 0
  else
    printf '\nMINT MIGRATION MANAGER — MENU\n'
    printf '1) Reconstruction with ChatGPT and Remote Desktop Commander (only method)\n'
    printf '2) Read the guide\n3) See the archived data\n'
    printf '4) See the software and its sources\n5) Prepare Remote Desktop Commander\n'
    printf '6) Check the SHA-256 integrity again\n7) Quit\n'
    printf "8) See what is not in the package\n"
    read -r -p 'Choice [1-8]: ' choice
    case "$choice" in
      1) choice=rebuild;; 2) choice=guide;; 3) choice=data;; 4) choice=software;;
      5) choice=desktop;; 6) choice=verify;; 7) choice=quit;; 8) choice=missing;;
      *) echo "Invalid choice."; continue;;
    esac
  fi
  case "$choice" in
    rebuild)
      show_info "The script checks the archive and its content, and extracts it without changing the system. Remote Desktop Commander then compares the two computers and prepares a plan. The installations, desktop changes and data copies are approved by batches."
      launch_terminal "RESTORE-CHATGPT.sh" "Reconstruction — Mint Migration Manager"
      ;;
    guide) open_document "RESTORE-GUIDE.md";;
    data) open_document "RESTORE-CATALOG.md";;
    missing) open_document "NOT-INCLUDED.md";;
    software) open_document "SOFTWARE-CATALOG.md";;
    desktop) open_document "DESKTOP-COMMANDER-SETUP.md";;
    verify)
      if sha256sum --strict -c SHA256SUMS.txt; then show_info "All the listed files are intact."
      else show_error "The SHA-256 check failed. Do not use this package."; exit 3; fi
      ;;
    quit) echo "No restoration started."; exit 0;;
    *) show_error "Unknown choice."; exit 2;;
  esac
done
"""
    dollar = chr(36)
    replacements = {
        "@DISPLAY@": dollar + "{DISPLAY-}",
        "@WAYLAND@": dollar + "{WAYLAND_DISPLAY-}",
        "@REQUIRED_FILES@": dollar + "{required_files[@]}",
        "@ARCHIVES@": dollar + "{archives[@]}",
        "@VALID_COUNT@": dollar + "{#valid[@]}",
        "@FIRST_ARCHIVE@": dollar + "{valid[0]}",
        "@UNREADABLE_FUNCTION@": UNREADABLE_FUNCTION.rstrip("\n"),
        "@SUMS_FUNCTION@": SUMS_FUNCTION.rstrip("\n"),
        "@VERSION@": APP_VERSION,
    }
    for marker, value in replacements.items():
        script = script.replace(marker, value)
    return script

DESKTOP_COMMANDER_PACKAGE = "@wonderwhy-er/desktop-commander"
# Desktop Commander 0.3 asks for Node.js 22.12 or newer (package.json, "engines").
NODE_MINIMUM = "22.12.0"
_PLAIN_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _read_package_version(path: Path) -> tuple[str, str] | None:
    """Version and Node.js minimum of an installed Desktop Commander package.json."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("name") != DESKTOP_COMMANDER_PACKAGE:
        return None
    version = str(data.get("version", ""))
    if not _PLAIN_VERSION.fullmatch(version):
        return None
    engines = data.get("engines") if isinstance(data.get("engines"), dict) else {}
    minimum = re.search(r"[0-9]+\.[0-9]+\.[0-9]+", str(engines.get("node", "")))
    return version, minimum.group(0) if minimum else ""


def desktop_commander_source(home: Path | None = None, run=subprocess.run, global_roots=None) -> dict:
    """Desktop Commander and Node.js versions on this computer, read without starting the agent.

    Desktop Commander is looked for in the npx cache and in npm's global folders. A value
    that cannot be read is recorded as "unknown". No path is recorded.
    """
    home = Path(home or os.path.expanduser("~"))
    found: list[tuple[tuple[int, ...], str, str, str]] = []
    places = [("npx cache", path) for path in (home / ".npm" / "_npx").glob(
        "*/node_modules/@wonderwhy-er/desktop-commander/package.json")]
    if global_roots is None:
        global_roots = [Path("/usr/local/lib/node_modules"), Path("/usr/lib/node_modules"),
                        home / ".local" / "lib" / "node_modules", home / ".npm-global" / "lib" / "node_modules"]
    global_roots = list(global_roots)
    try:
        done = run(["npm", "root", "-g"], capture_output=True, text=True, timeout=10, check=False)
        if done.returncode == 0 and done.stdout.strip().startswith("/"):
            global_roots.insert(0, Path(done.stdout.strip()))
    except (OSError, subprocess.SubprocessError):
        pass
    for root in dict.fromkeys(global_roots):
        places.append(("npm global", root / "@wonderwhy-er" / "desktop-commander" / "package.json"))
    for origin, path in places:
        read = _read_package_version(path)
        if read:
            found.append((_version_key(read[0]), read[0], read[1], origin))
    node = "unknown"
    try:
        done = run(["node", "--version"], capture_output=True, text=True, timeout=10, check=False)
        text = done.stdout.strip().lstrip("v")
        if done.returncode == 0 and _PLAIN_VERSION.fullmatch(text):
            node = text
    except (OSError, subprocess.SubprocessError):
        pass
    best = max(found) if found else None
    minimum = best[2] if best and best[2] else NODE_MINIMUM
    if _version_key(minimum) < _version_key(NODE_MINIMUM):
        minimum = NODE_MINIMUM
    return {
        "desktop_commander_version": best[1] if best else "unknown",
        "desktop_commander_found_in": best[3] if best else "",
        "node_version": node,
        "node_minimum": minimum,
    }


# Started in its own terminal by RESTORE-CHATGPT.sh. It never pipes a download into a
# shell: Node.js comes from nodejs.org and is checked against SHASUMS256.txt, Desktop
# Commander comes from npm at a version shown first, and each install waits for a “yes”.
# Any failure keeps the window open with a plain explanation.
AGENT_SCRIPT = r"""#!/usr/bin/env bash
# Mint Migration Manager — starts the Desktop Commander Remote agent of the migration.
# No download is passed to a shell. Node.js comes from nodejs.org and is only
# installed after a check with SHASUMS256.txt; Desktop Commander comes from npm, at
# a displayed version. Each installation waits for a “yes”. Everything stays in the
# home folder (no sudo). If something fails, this window stays open.
set -uo pipefail
HERE="$(cd -- "$(dirname -- "$0")" && pwd -P)"
SELF="$HERE/$(basename -- "$0")"
PACKAGE="@wonderwhy-er/desktop-commander"
TOOLS="$HOME/.local/lib/mint-migration-agent"
NODE_DIR="$TOOLS/node"
AGENT_DIR="$TOOLS/desktop-commander"
DOWNLOADS="$HERE/downloads"
RELAUNCH="bash $(printf '%q' "$SELF")"

pause_and_exit() {
  trap - INT TERM HUP
  echo
  printf '%s' "Press Enter to close."
  read -r _ || true
  echo
  exit "$1"
}
fail() {
  echo
  echo "FAILED: $1"
  if [[ -n "${2-}" ]]; then echo "$2"; fi
  echo "To try again: $RELAUNCH"
  pause_and_exit 1
}
trap 'echo; echo "Stopped with Ctrl+C."; echo "To start the agent again: $RELAUNCH"; pause_and_exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

ask_yes() {
  local answer=""
  printf '%s' "$1 Type “yes” to continue (any other answer cancels): "
  read -r answer || answer=""
  [[ "$answer" == "yes" || "$answer" == "oui" ]]
}
version_at_least() {
  [[ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n 1)" == "$2" ]]
}
download() {
  rm -f -- "${2:?}.part"
  curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 2 -o "${2:?}.part" "$1" && mv -f -- "${2:?}.part" "$2"
}

SOURCE_INFO="$(python3 - "$HERE/DESKTOP-COMMANDER-SOURCE.json" <<'PY'
import json, re, sys
values = {"desktop_commander_version": "unknown", "node_version": "unknown", "node_minimum": "22.12.0"}
try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        data = json.load(stream)
    for key in values:
        value = str(data.get(key, ""))
        if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
            values[key] = value
except (OSError, ValueError, AttributeError):
    pass
print(values["desktop_commander_version"], values["node_version"], values["node_minimum"])
PY
)" || SOURCE_INFO="unknown unknown 22.12.0"
read -r DC_RECORDED NODE_RECORDED NODE_MINIMUM <<< "$SOURCE_INFO"
version_at_least "$NODE_MINIMUM" "22.12.0" || NODE_MINIMUM="22.12.0"

echo "Desktop Commander Remote agent for the migration"
echo "Read on the old computer: Desktop Commander $DC_RECORDED, Node.js $NODE_RECORDED."
echo "Node.js $NODE_MINIMUM or later is needed, with npm."
echo

NODE_BIN=""
find_node() {
  local candidate version
  for candidate in "$NODE_DIR/current/bin/node" "$(command -v node 2>/dev/null || true)"; do
    [[ -n "$candidate" && -x "$candidate" ]] || continue
    version="$("$candidate" --version 2>/dev/null || true)"
    version="${version#v}"
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || continue
    if ! version_at_least "$version" "$NODE_MINIMUM"; then
      echo "Node.js $version found ($candidate): too old for Desktop Commander."
      continue
    fi
    if [[ ! -x "$(dirname -- "$candidate")/npm" ]] && ! command -v npm >/dev/null 2>&1; then
      echo "Node.js $version found ($candidate), but npm is missing."
      continue
    fi
    NODE_BIN="$(dirname -- "$candidate")"
    echo "Node.js $version used: $candidate"
    return 0
  done
  return 1
}

install_node() {
  local arch version origin name base expected actual size
  if ! command -v curl >/dev/null 2>&1; then
    echo "Install curl in another terminal: sudo apt update && sudo apt install curl"
    fail "curl is missing: Node.js cannot be downloaded." "Nothing was installed."
  fi
  case "$(uname -m)" in
    x86_64|amd64) arch="x64" ;;
    aarch64|arm64) arch="arm64" ;;
    *) fail "processor $(uname -m) not supported by this script." "Install Node.js $NODE_MINIMUM or later from https://nodejs.org, then try again." ;;
  esac
  mkdir -p -- "$DOWNLOADS" || fail "the folder $DOWNLOADS cannot be created."
  if [[ "$NODE_RECORDED" != "unknown" ]] && version_at_least "$NODE_RECORDED" "$NODE_MINIMUM"; then
    version="$NODE_RECORDED"
    origin="the version of the old computer"
  else
    echo "Looking for the current LTS version: https://nodejs.org/dist/index.json"
    download "https://nodejs.org/dist/index.json" "$DOWNLOADS/node-index.json" ||
      fail "nodejs.org does not answer: the Internet connection may be down." "Nothing was installed."
    version="$(python3 - "$DOWNLOADS/node-index.json" "$arch" <<'PY'
import json, re, sys
try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        entries = json.load(stream)
    for entry in entries:
        version = str(entry.get("version", "")).lstrip("v")
        if entry.get("lts") and "linux-" + sys.argv[2] in entry.get("files", []) \
                and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            print(version)
            break
except (OSError, ValueError, AttributeError, TypeError):
    pass
PY
)"
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "no readable LTS version in the list of nodejs.org." "Nothing was installed."
    origin="the current LTS version of nodejs.org"
  fi
  name="node-v$version-linux-$arch.tar.xz"
  base="https://nodejs.org/dist/v$version"
  echo "Downloading Node.js $version ($origin) and its list of sums:"
  echo "  $base/$name"
  echo "  $base/SHASUMS256.txt"
  if ! download "$base/SHASUMS256.txt" "$DOWNLOADS/SHASUMS256.txt" || ! download "$base/$name" "$DOWNLOADS/$name"; then
    fail "the download of Node.js $version failed (connection down or address not found)." "Nothing was installed."
  fi
  expected="$(awk -v n="$name" '$2 == n { print $1 }' "$DOWNLOADS/SHASUMS256.txt")"
  actual="$(sha256sum -- "$DOWNLOADS/$name" | cut -d ' ' -f 1)"
  if [[ ! "$expected" =~ ^[0-9a-f]{64}$ || "$expected" != "$actual" ]]; then
    rm -f -- "${DOWNLOADS:?}/${name:?}"
    fail "the SHA-256 sum of $name does not match SHASUMS256.txt of nodejs.org." "The downloaded file was deleted; nothing was installed."
  fi
  size="$(stat -c %s -- "$DOWNLOADS/$name")"
  echo
  echo "Node.js $version downloaded and checked:"
  echo "  address: $base/$name"
  echo "  file: $DOWNLOADS/$name ($size bytes)"
  echo "  SHA-256: $actual (identical to SHASUMS256.txt of nodejs.org)"
  echo "  installed in: $NODE_DIR/node-v$version-linux-$arch (home folder, without sudo)"
  ask_yes "Install Node.js $version there?" ||
    fail "installation of Node.js cancelled at your request." "Nothing was installed."
  if ! { mkdir -p -- "$NODE_DIR" && tar -xJf "$DOWNLOADS/$name" -C "$NODE_DIR" --no-same-owner &&
         ln -sfn -- "node-v$version-linux-$arch" "$NODE_DIR/current"; }; then
    fail "the extraction of Node.js into $NODE_DIR failed."
  fi
  echo "Node.js $version installed: $NODE_DIR/current"
}

installed_agent_version() {
  python3 - "$AGENT_DIR/node_modules/@wonderwhy-er/desktop-commander/package.json" <<'PY' 2>/dev/null || true
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    print(json.load(stream).get("version", ""))
PY
}

node_does_not_start() {
  local problem
  problem="$("$NODE_DIR/current/bin/node" --version 2>&1 | tail -n 1)"
  echo "Message from Node.js: $problem"
  if [[ "$problem" == *libatomic* ]]; then
    echo "A system library is missing. Install it in another terminal: sudo apt install libatomic1"
  fi
  fail "Node.js, installed in $NODE_DIR/current, does not start." "Once the problem is solved, start this script again: Node.js will not be downloaded again."
}

if ! find_node; then
  [[ ! -e "$NODE_DIR/current/bin/node" ]] || node_does_not_start
  echo "Node.js $NODE_MINIMUM or later, with npm, is missing: it will be taken from nodejs.org."
  install_node
  find_node || node_does_not_start
fi
export PATH="$NODE_BIN:$PATH"
command -v npm >/dev/null 2>&1 || fail "npm was not found beside Node.js."

# On the old computer, Desktop Commander was started by npx with the tag “latest”:
# the new installation takes the latest published version, resolved here once (30 s
# at most, without another attempt), then installed at this exact number.
# If the registry does not answer, the version of the old computer is offered.
INSTALLED="$(installed_agent_version)"
[[ "$INSTALLED" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || INSTALLED=""
echo "Looking for the latest published version of Desktop Commander (npm registry, 30 s at most)…"
LATEST="$(timeout --foreground 30 npm view "$PACKAGE" version --fetch-retries=0 --fetch-timeout=15000 2>/dev/null | tail -n 1)"
if [[ "$LATEST" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  WANTED="$LATEST"
  LABEL="$LATEST (latest)"
elif [[ "$DC_RECORDED" != "unknown" ]]; then
  echo "The npm registry does not answer: the latest version is unknown; the version of the old computer is offered."
  WANTED="$DC_RECORDED"
  LABEL="$DC_RECORDED (version of the old computer)"
elif [[ -n "$INSTALLED" ]]; then
  echo "The npm registry does not answer: the version already installed is used."
  WANTED="$INSTALLED"
  LABEL="$INSTALLED (already installed)"
else
  fail "the npm registry does not answer: the Internet connection may be down." "Nothing was installed."
fi
echo "Desktop Commander — old computer: $DC_RECORDED; to be installed: $LABEL"
if [[ "$INSTALLED" == "$WANTED" ]]; then
  echo "Desktop Commander $WANTED is already installed: $AGENT_DIR (nothing to install)."
else
  echo
  if [[ -n "$INSTALLED" ]]; then
    echo "Version installed here at the moment: $INSTALLED."
  fi
  echo "Desktop Commander $WANTED is going to be installed with npm, which checks each"
  echo "downloaded package with the integrity sum (sha512) published by the registry."
  echo "Command: npm install --prefix $(printf '%q' "$AGENT_DIR") --no-fund --no-audit $PACKAGE@$WANTED"
  if ask_yes "Install Desktop Commander $WANTED?"; then
    if ! { mkdir -p -- "$AGENT_DIR" && npm install --prefix "$AGENT_DIR" --no-fund --no-audit "$PACKAGE@$WANTED"; }; then
      fail "npm could not install Desktop Commander $WANTED (connection down?)."
    fi
    echo "Desktop Commander $WANTED installed (old computer: $DC_RECORDED)."
  elif [[ -n "$INSTALLED" ]]; then
    echo "Update refused: Desktop Commander $INSTALLED, already installed, is kept."
  else
    fail "installation of Desktop Commander cancelled at your request." "Nothing was installed."
  fi
fi
AGENT="$AGENT_DIR/node_modules/.bin/desktop-commander"
[[ -x "$AGENT" ]] || fail "program of the agent not found: $AGENT"
echo
echo "Starting the agent: $AGENT remote"
echo "Before confirming the device, check that the code of the browser is identical to the one of this terminal."
"$AGENT" remote
status=$?
echo
if (( status == 0 )); then
  echo "The Desktop Commander agent has stopped."
else
  echo "FAILED: the Desktop Commander agent stopped with the code $status."
fi
echo "To start it again: $RELAUNCH"
pause_and_exit "$status"
"""


def agent_script() -> str:
    return AGENT_SCRIPT


def chatgpt_script(archive_name: str, stamp: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", archive_name):
        raise ValueError("Invalid archive name")
    if not archive_name.endswith((".tar.zst", ".tar.xz")):
        raise ValueError("Invalid archive format")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", stamp):
        raise ValueError("Invalid time stamp")
    script = r'''#!/usr/bin/env bash
set -Eeuo pipefail
INFO_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
PACKAGE_DIR="$(realpath -e -- "$INFO_DIR/..")"
PACKAGE_REAL="$PACKAGE_DIR"
cd "$INFO_DIR"
MISSING_PACKAGES=()
@@UNREADABLE_FUNCTION@@
@@SUMS_FUNCTION@@
need() {
  local tool="$1" package="$2"
  command -v "$tool" >/dev/null 2>&1 && return 0
  echo "Missing tool: $tool (package $package)" >&2
  case " ${MISSING_PACKAGES[*]-} " in *" $package "*) ;; *) MISSING_PACKAGES+=("$package");; esac
}
for tool in sha256sum realpath mktemp df tail tr cp numfmt; do need "$tool" coreutils; done
need tar tar
need awk mawk
need grep grep
need python3 python3
need pgrep procps
need findmnt util-linux
case "@@ARCHIVE@@" in *.tar.zst) need zstd zstd;; *) need xz xz-utils;; esac
if (( ${#MISSING_PACKAGES[@]} )); then
  echo "Run this command, then start again:" >&2
  echo "  sudo apt update && sudo apt install ${MISSING_PACKAGES[*]}" >&2
  exit 2
fi
[[ -f "$INFO_DIR/SHA256SUMS.txt" && ! -L "$INFO_DIR/SHA256SUMS.txt" ]] || {
  echo "Checksum file SHA256SUMS.txt missing or invalid." >&2; exit 2;
}
for required in "$PACKAGE_DIR/@@ARCHIVE@@" "$INFO_DIR/manifest-summary.json" "$INFO_DIR/COPY_WARNINGS.json" "$INFO_DIR/NOT-INCLUDED.md" "$INFO_DIR/RESTORE-GUIDE.md" "$INFO_DIR/CHATGPT-RESTORE-PROMPT.md" "$INFO_DIR/README.txt" "$PACKAGE_DIR/RESTORE.sh" "$INFO_DIR/RESTORE-CHATGPT.sh" "$INFO_DIR/RESTORE-PREFLIGHT.py" "$INFO_DIR/RESTORE-CATALOG.json" "$INFO_DIR/RESTORE-CATALOG.md" "$INFO_DIR/SOFTWARE-CATALOG.md" "$INFO_DIR/DESKTOP-COMMANDER-SETUP.md" "$INFO_DIR/DESKTOP-COMMANDER-SETUP-PROMPT.md"; do
  [[ -f "$required" && ! -L "$required" ]] || { echo "File missing or symbolic link refused: $required" >&2; exit 2; }
done
ARCHIVE="$PACKAGE_DIR/@@ARCHIVE@@"
if [[ ! -r "$ARCHIVE" ]]; then
  unreadable_text "$ARCHIVE" "$PACKAGE_DIR" >&2
  exit 2
fi
sha256sum --strict -c SHA256SUMS.txt || {
  echo "The SHA-256 check failed: the package is damaged or incomplete. No data was extracted." >&2
  exit 3
}
sums_are_complete "@@ARCHIVE@@" "../RESTORE.sh" manifest-summary.json COPY_WARNINGS.json NOT-INCLUDED.md RESTORE-CHATGPT.sh RESTORE-PREFLIGHT.py RESTORE-CATALOG.json CHATGPT-RESTORE-PROMPT.md || {
  echo "The package is damaged or incomplete. No data was extracted." >&2
  exit 3
}
SUMMARY="$INFO_DIR/manifest-summary.json"
if [[ "$ARCHIVE" == *.tar.zst ]]; then
  CODEC="zstd"
elif [[ "$ARCHIVE" == *.tar.xz ]]; then
  CODEC="xz"
else
  echo "Unknown archive format." >&2
  exit 2
fi
[[ -f "$SUMMARY" && ! -L "$SUMMARY" ]] || {
  echo "manifest-summary.json missing or symbolic link refused." >&2; exit 2;
}

PREFLIGHT_JSON="$(python3 "$INFO_DIR/RESTORE-PREFLIGHT.py" "$ARCHIVE" "$CODEC" --json)"
python3 - "$PREFLIGHT_JSON" <<'PY'
import json
import sys
try:
    s = json.loads(sys.argv[1])
    print("TAR pre-check passed: %d entries, %d files, %d symbolic links, %d hard links, %d FIFOs, %d sparse files." %
          (s["members"], s["files"], s["symlinks"], s["hardlinks"], s["fifos"], s["sparse_files"]))
    print("Volume to plan for: %d bytes (careful estimate)." % int(s["allocated_bytes"]))
    if s.get("setuid_files") or s.get("setgid_files"):
        print("WARNING: %s setuid files and %s setgid files detected; check the permissions before the restoration." %
              (s.get("setuid_files", 0), s.get("setgid_files", 0)))
        for path in s.get("special_permission_paths", [])[:20]:
            print("  special permission: %s" % path)
except Exception as exc:
    print("Incomplete pre-check result: %s" % exc, file=sys.stderr)
    raise SystemExit(2)
PY

DEFAULT_PARENT="$HOME"
PARENT_REAL=""
DEST=""
DEST_CREATED=0
KEEP_DEST=0
# Deletes an extraction folder of this package, and nothing else: first make its
# folders writable (the archive may contain read-only ones), then the content, and
# the marker last. If something remains, the marker remains too: the next start
# will report the folder as partial.
remove_extraction() {
  local target="$1" resolved=""
  resolved="$(realpath -e -- "$target" 2>/dev/null)" || return 1
  case "$resolved" in
    "$PARENT_REAL/Mint-Restore-ChatGPT-@@STAMP@@-"*) ;;
    *) echo "Deletion refused: $resolved is not an extraction folder of this package." >&2; return 1;;
  esac
  [[ -d "$resolved" && ! -L "$resolved" && "$resolved" != "$PARENT_REAL" && "$resolved" != "/" ]] || return 1
  [[ -e "$resolved/.mint-restore-in-progress" ]] || printf 'pid=0\n' > "$resolved/.mint-restore-in-progress" 2>/dev/null || true
  find "$resolved" -xdev -type d ! -perm -u=rwx -exec chmod u+rwx -- {} \; 2>/dev/null || true
  find "$resolved" -xdev -mindepth 1 -maxdepth 1 ! -name .mint-restore-in-progress \
    -exec rm -rf --one-file-system -- {} + 2>/dev/null || true
  if [[ -z "$(find "$resolved" -mindepth 1 -maxdepth 1 ! -name .mint-restore-in-progress -print -quit 2>/dev/null)" ]]; then
    rm -f -- "${resolved:?}/.mint-restore-in-progress" && rmdir -- "${resolved:?}" && return 0
  fi
  return 1
}
cleanup_restore_destination() {
  local status=$?
  trap - EXIT INT TERM HUP
  if [[ "$DEST_CREATED" == "1" && "$KEEP_DEST" != "1" && -n "$DEST" && -n "$PARENT_REAL" ]]; then
    echo >&2
    if remove_extraction "$DEST"; then
      echo "Preparation interrupted: the extraction folder created by this run was deleted ($DEST)." >&2
      echo "Nothing else was touched. Start RESTORE.sh again to begin anew." >&2
    else
      echo "Preparation interrupted: the partial extraction folder could not be deleted entirely: $DEST" >&2
      echo "It remains marked as partial. At the next start, the script offers to delete it (after a “yes”) or to use a new folder." >&2
    fi
  fi
  exit "$status"
}
# Identity of a run, written in the marker: process number, identifier of the
# system start and start time of the process (field 22 of /proc/PID/stat, counted
# after the parenthesis that closes the name).
process_start_time() {
  local stat="" rest="" fields=()
  stat="$(cat "/proc/$1/stat" 2>/dev/null)" || return 1
  rest="${stat##*) }"
  read -r -a fields <<< "$rest"
  [[ "${fields[19]-}" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "${fields[19]}"
}
BOOT_ID="$(tr -cd '0-9a-f-' < /proc/sys/kernel/random/boot_id 2>/dev/null || true)"
SELF_START="$(process_start_time "$$" || true)"
extraction_owner_is_running() {
  local marker="$1" key="" value="" owner="" owner_boot="" owner_start="" locked="" lock_status=0
  while IFS='=' read -r key value; do
    case "$key" in
      pid) [[ "$value" =~ ^[0-9]+$ ]] && owner="$value" ;;
      boot) [[ "$value" =~ ^[0-9a-f-]+$ ]] && owner_boot="$value" ;;
      start) [[ "$value" =~ ^[0-9]+$ ]] && owner_start="$value" ;;
      lock) [[ "$value" == "1" ]] && locked=1 ;;
    esac
  done 2>/dev/null < "$marker"
  # The launcher keeps a lock (flock) on its marker during the extraction: it is
  # visible from another process namespace and disappears with the process.
  if [[ -n "$locked" ]] && command -v flock >/dev/null 2>&1; then
    flock -n -E 75 "$marker" true 2>/dev/null || lock_status=$?
    [[ "$lock_status" == "0" ]] && return 1
    [[ "$lock_status" == "75" ]] && return 0
  fi
  [[ -n "$owner" && "$owner" != "0" && "$owner" != "$$" ]] || return 1
  tr '\0' ' ' < "/proc/$owner/cmdline" 2>/dev/null | grep -q 'RESTORE-CHATGPT' || return 1
  # Marker of an older launcher (number alone): the number and the name are enough.
  [[ -z "$owner_start" ]] && return 0
  [[ -n "$BOOT_ID" && "$owner_boot" == "$BOOT_ID" ]] || return 1
  [[ "$(process_start_time "$owner" || true)" == "$owner_start" ]]
}
trap cleanup_restore_destination EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

while true; do
  read -e -r -p "Working folder for the extraction [$DEFAULT_PARENT]: " answer
  if [[ -n "$answer" ]]; then PARENT="$answer"; else PARENT="$DEFAULT_PARENT"; fi
  [[ -d "$PARENT" ]] || { echo "This folder does not exist."; continue; }
  PARENT_REAL="$(realpath -e -- "$PARENT")"
  [[ -d "$PARENT_REAL" && ! -L "$PARENT_REAL" ]] || { echo "Invalid target folder."; continue; }
  case "$PARENT_REAL/" in
    "$PACKAGE_REAL/"*) echo "Choose a folder outside the source package."; continue ;;
  esac

  FS_TYPE="$(findmnt -n -o FSTYPE -T "$PARENT_REAL" 2>/dev/null || true)"
  case "$FS_TYPE" in
    ext2|ext3|ext4|btrfs|xfs|f2fs|zfs|jfs|reiserfs|overlay|tmpfs)
      echo "Target file system: $FS_TYPE (supported)."
      ;;
    *)
      if [[ -n "$FS_TYPE" ]]; then
        echo "Target file system not supported for a Linux archive: $FS_TYPE."
      else
        echo "Target file system unknown, it cannot be checked."
      fi
      echo "Choose a POSIX file system that supports links, permissions and extended attributes (for example ext4, btrfs or xfs)."
      continue
      ;;
  esac

  SPACE_INFO="$(python3 - "$PARENT_REAL" "$PREFLIGHT_JSON" <<'PY'
import json
import os
import sys
try:
    parent = os.path.realpath(sys.argv[1])
    result = json.loads(sys.argv[2])
    allocated = int(result.get("allocated_bytes", 0))
    if allocated <= 0:
        raise ValueError("allocated_bytes missing or zero")
    margin = (allocated * 15 + 99) // 100
    required = allocated + margin + 2 * 1024**3
    st = os.statvfs(parent)
    available = int(st.f_bavail) * int(st.f_frsize)
    print("%d %d %d" % (allocated, required, available))
    print("Space: %d bytes needed (%d allocated + 15%% + 2 GiB), %d available." %
          (required, allocated, available))
    if available < required:
        raise SystemExit(3)
except SystemExit:
    raise
except Exception as exc:
    print("The space cannot be checked: %s" % exc, file=sys.stderr)
    raise SystemExit(2)
PY
)" || {
    [[ -z "$SPACE_INFO" ]] || printf '%s\n' "$SPACE_INFO" | tail -n 1
    echo "Not enough free space, or it cannot be measured; choose another folder."
    continue
  }
  read -r ALLOCATED_BYTES REQUIRED_BYTES AVAILABLE_BYTES <<< "$SPACE_INFO"
  printf 'Space pre-check: %s allocated, %s needed, %s available.\n' "$ALLOCATED_BYTES" "$REQUIRED_BYTES" "$AVAILABLE_BYTES"

  # An earlier preparation stopped abruptly (power cut, SIGKILL) leaves a marked
  # partial folder. It is never reused: the user chooses to delete it (after a
  # “yes”) or to leave it and use a new folder.
  # A folder is only “in progress” if its launcher is still alive: same process
  # number, same system start and same start time of the process. A reused number
  # (other process namespace, restart), or this very run,
  # does not count.
  shopt -s nullglob
  for stale in "$PARENT_REAL"/Mint-Restore-ChatGPT-@@STAMP@@-*; do
    [[ -d "$stale" && ! -L "$stale" ]] || continue
    if [[ -f "$stale/.mint-restore-in-progress" && ! -L "$stale/.mint-restore-in-progress" ]]; then
      if extraction_owner_is_running "$stale/.mint-restore-in-progress"; then
        echo "Extraction in progress in another run: $stale (left as it is)."
        continue
      fi
    elif [[ -f "$stale/RESTORE-ASSISTANT-INFO/CHATGPT-RESTORE-PROMPT.md" ]]; then
      continue
    fi
    echo
    echo "Partial extraction folder found (an earlier preparation was interrupted):"
    echo "  $stale"
    echo "It will not be reused: its content may be incomplete."
    echo "  1) delete this partial folder"
    echo "  2) leave it as it is and use a new folder"
    stale_choice=""
    read -r -p "Your choice [2]: " stale_choice || stale_choice=""
    if [[ "$stale_choice" == "1" ]]; then
      stale_confirm=""
      read -r -p "Type “yes” to delete this partial folder for good: " stale_confirm || stale_confirm=""
      if [[ "$stale_confirm" == "yes" || "$stale_confirm" == "oui" ]]; then
        if remove_extraction "$stale"; then
          echo "Partial folder deleted: $stale"
        else
          echo "Incomplete deletion: $stale remains marked as partial."
        fi
      else
        echo "Nothing was deleted; a new folder will be used."
      fi
    else
      echo "Partial folder left as it is; a new folder will be used."
    fi
  done
  shopt -u nullglob
  break
done

DEST="$(mktemp -d "$PARENT_REAL/Mint-Restore-ChatGPT-@@STAMP@@-XXXXXX")"
DEST_CREATED=1
[[ -d "$DEST" && ! -L "$DEST" ]] || { echo "Invalid mktemp folder." >&2; exit 2; }
DEST_REAL="$(realpath -e -- "$DEST")"
case "$DEST_REAL" in
  "$PARENT_REAL/Mint-Restore-ChatGPT-@@STAMP@@-"*) ;;
  *) echo "Temporary folder outside the chosen parent; extraction refused." >&2; exit 2;;
esac
printf 'pid=%s\nboot=%s\nstart=%s\n' "$$" "$BOOT_ID" "$SELF_START" > "$DEST/.mint-restore-in-progress"
# Lock held until the marker is removed; tar inherits it during the extraction.
if command -v flock >/dev/null 2>&1 && { exec 9<"$DEST/.mint-restore-in-progress"; } 2>/dev/null; then
  if flock -n 9 2>/dev/null; then
    printf 'lock=1\n' >> "$DEST/.mint-restore-in-progress"
  else
    exec 9<&-
  fi
fi
echo "Working folder: $DEST"
echo "Local extraction without privileges: no data is applied to the system."
echo "No local restore script was run: the old internal markers are inert data."
echo "After a failure or Ctrl+C, this extraction folder is deleted. After an abrupt stop, the next start reports it as partial and offers to delete it (after a “yes”) or to use a new folder."
if [[ "$CODEC" == "zstd" ]]; then
  tar --zstd --warning=no-unknown-keyword --no-same-owner --no-same-permissions --acls --xattrs --delay-directory-restore -xf "$ARCHIVE" -C "$DEST"
else
  tar -J --warning=no-unknown-keyword --no-same-owner --no-same-permissions --acls --xattrs --delay-directory-restore -xf "$ARCHIVE" -C "$DEST"
fi
[[ -d "$DEST/migration" && ! -L "$DEST/migration" &&
   -f "$DEST/migration/manifest.json" && ! -L "$DEST/migration/manifest.json" &&
   -f "$DEST/migration/data-roots.json" && ! -L "$DEST/migration/data-roots.json" ]] || {
  echo "Migration manifest missing or invalid; no change was made to the system." >&2
  exit 3
}
PROMPT_DIR="$DEST/RESTORE-ASSISTANT-INFO"
mkdir -- "$PROMPT_DIR"
printf '%s\n' "$PREFLIGHT_JSON" > "$PROMPT_DIR/RESTORE-PREFLIGHT-RESULT.json"
python3 - "$PREFLIGHT_JSON" <<'PY'
import json,sys
s=json.loads(sys.argv[1])
print("Pre-check confirmed: %d entries, %d files, %d symbolic links, %d hard links, %d FIFOs, %d sparse files; %d bytes allocated (careful estimate)." %
      (s["members"], s["files"], s["symlinks"], s["hardlinks"], s["fifos"], s["sparse_files"], s["allocated_bytes"]))
PY
for name in RESTORE-GUIDE.md manifest-summary.json COPY_WARNINGS.json NOT-INCLUDED.md README.txt RESTORE-CATALOG.json RESTORE-CATALOG.md SOFTWARE-CATALOG.md DESKTOP-COMMANDER-SETUP.md; do
  cp -- "$INFO_DIR/$name" "$PROMPT_DIR/$name"
done
if [[ -f "$INFO_DIR/DESKTOP-COMMANDER-SOURCE.json" && ! -L "$INFO_DIR/DESKTOP-COMMANDER-SOURCE.json" ]]; then
  cp -- "$INFO_DIR/DESKTOP-COMMANDER-SOURCE.json" "$PROMPT_DIR/DESKTOP-COMMANDER-SOURCE.json"
fi
AGENT_SCRIPT="$PROMPT_DIR/START-DESKTOP-COMMANDER.sh"
cat > "$AGENT_SCRIPT" <<'MINT_AGENT_SCRIPT_END'
@@AGENT_SCRIPT@@
MINT_AGENT_SCRIPT_END
chmod 0755 "$AGENT_SCRIPT"
PROMPT_FILE="$PROMPT_DIR/CHATGPT-RESTORE-PROMPT.md"
SETUP_PROMPT="$PROMPT_DIR/DESKTOP-COMMANDER-SETUP-PROMPT.md"
python3 - "$INFO_DIR/CHATGPT-RESTORE-PROMPT.md" "$PROMPT_FILE" "$INFO_DIR/DESKTOP-COMMANDER-SETUP-PROMPT.md" "$SETUP_PROMPT" "$DEST" "$HOME" "$ARCHIVE" <<'PY'
from pathlib import Path
import shlex
import sys
restore_source=Path(sys.argv[1]).read_text(encoding="utf-8")
setup_source=Path(sys.argv[3]).read_text(encoding="utf-8")
root=str(Path(sys.argv[5]).resolve())
home=str(Path(sys.argv[6]).resolve())
archive=shlex.quote(str(Path(sys.argv[7]).resolve()))
Path(sys.argv[2]).write_text(
    restore_source.replace("__RESTORE_ROOT__",root).replace("__ARCHIVE_PATH__",archive),
    encoding="utf-8"
)
Path(sys.argv[4]).write_text(
    setup_source.replace("__RESTORE_ROOT__",root).replace("__TARGET_HOME__",home),
    encoding="utf-8"
)
PY

# The working package is complete; remove the marker before disabling the cleanup.
# Normal interruptions before this point are cleaned.
rm -f -- "$DEST/.mint-restore-in-progress"
exec 9<&- 2>/dev/null || true
KEEP_DEST=1
DEST_CREATED=0

echo "Preparation finished: the archive was extracted without privileges and without any copy to the system."
echo "Step 1/3: connect the Remote Desktop Commander application to ChatGPT."
REMOTE_APP_URL="https://chatgpt.com/apps/remote-desktop-commander/asdk_app_6a057d268ebc81919918d37eec718425"
if command -v xdg-open >/dev/null 2>&1; then
  xdg-open "$REMOTE_APP_URL" >/dev/null 2>&1 || true
else
  echo "Open this page and connect the application: $REMOTE_APP_URL"
fi
echo "The Linux agent starts in a separate terminal. It runs no download through a shell:"
echo "Node.js comes from nodejs.org (checked with SHASUMS256.txt), Desktop Commander from npm at a displayed"
echo "version, and each installation waits for your “yes”. If something fails, the terminal stays open."
read -r -p "Once the application is connected in ChatGPT, press Enter to open the terminal of the agent: " _ || true
AGENT_COMMAND="bash $(printf '%q' "$AGENT_SCRIPT")"
if pgrep -af '[d]esktop-commander.*remote|[r]emote-linux.sh|[n]px.*desktop-commander.*remote' >/dev/null 2>&1; then
  echo "A Desktop Commander Remote agent seems to be running already; no second agent is started."
elif command -v gnome-terminal >/dev/null 2>&1; then
  gnome-terminal --title="Desktop Commander Remote — migration" -- bash -l "$AGENT_SCRIPT" >/dev/null 2>&1 &
  echo "Terminal of the agent opened. Check the code of the browser, then confirm the device."
elif command -v x-terminal-emulator >/dev/null 2>&1; then
  x-terminal-emulator -e bash -l "$AGENT_SCRIPT" >/dev/null 2>&1 &
  echo "Terminal of the agent opened. Check the code of the browser, then confirm the device."
else
  echo "No graphical terminal detected. Open a separate terminal and run:"
  echo "  $AGENT_COMMAND"
fi
echo
echo "Step 2/3: pair the PC, then in a NEW ChatGPT conversation, send the"
echo "configuration prompt copied below. It limits the file tools to the"
echo "extracted folder and to the target home folder, then asks for a restart"
echo "of the agent. This restriction does not block the terminal commands."
CLIPBOARD_OK=0
if command -v wl-copy >/dev/null 2>&1; then
  wl-copy < "$SETUP_PROMPT" && CLIPBOARD_OK=1 || true
elif command -v xclip >/dev/null 2>&1; then
  xclip -selection clipboard -i < "$SETUP_PROMPT" && CLIPBOARD_OK=1 || true
elif command -v xsel >/dev/null 2>&1; then
  xsel --clipboard --input < "$SETUP_PROMPT" && CLIPBOARD_OK=1 || true
fi
if (( CLIPBOARD_OK )); then
  echo "Configuration prompt copied to the clipboard."
else
  echo "Open and copy this prompt: $SETUP_PROMPT"
fi
echo
echo "Step 3/3: once the agent has restarted and is Online again,"
echo "open a separate ChatGPT conversation and send:"
echo "$PROMPT_FILE"
echo "Extracted folder kept: $DEST"
echo "Preparation guide: $PROMPT_DIR/DESKTOP-COMMANDER-SETUP.md"
echo "To start the agent again later: $AGENT_COMMAND"
'''
    if "MINT_AGENT_SCRIPT_END" in AGENT_SCRIPT:
        raise ValueError("Invalid script of the agent")
    return (script.replace("@@UNREADABLE_FUNCTION@@", UNREADABLE_FUNCTION.rstrip("\n"))
            .replace("@@SUMS_FUNCTION@@", SUMS_FUNCTION.rstrip("\n"))
            .replace("@@AGENT_SCRIPT@@", AGENT_SCRIPT.rstrip("\n"))
            .replace("@@ARCHIVE@@", archive_name).replace("@@STAMP@@", stamp))


def prompt_file() -> str:
    return restore_assistant.chatgpt_restore_prompt()


def guide_file() -> str:
    return restore_assistant.restore_guide()



def quick_readme(compression_label: str, archive_name: str) -> str:
    return (
        "SINGLE ENTRY POINT: start RESTORE.sh at the root of the package.\n"
        "A single path: reconstruction with ChatGPT and Remote Desktop Commander.\n"
        "The software is installed again; the desktop is adapted; the data is copied selectively.\n"
        "No local merge of the home folder and no global overwriting of the system is offered.\n"
        "UNENCRYPTED package: protect the medium and do not share the secrets.\n"
        f"Compression: {compression_label}; archive: {archive_name}.\n"
        "The technical scripts and catalogues are in RESTORE-INFO/.\n"
        "NOT-INCLUDED.md names what is not in the package: read it before erasing the old computer.\n"
    )



def ensure_guided_preflight(guided_path: Path, archive_name: str) -> None:
    """Rebase a preserved guided script into RESTORE-INFO and inject TAR preflight."""
    source = guided_path.read_text(encoding="utf-8")

    # The launcher now lives in RESTORE-INFO, while the payload archive remains
    # one directory above. Keep HERE as the documentation/scripts directory.
    source = source.replace(
        'HERE="$(cd -- "$(dirname -- "$0")" && pwd)"',
        'INFO_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"' + "\n"
        + 'PACKAGE_DIR="$(realpath -e -- "$INFO_DIR/..")"' + "\n"
        + 'HERE="$INFO_DIR"',
        1,
    )
    source = source.replace(
        f'ARCHIVE="$HERE/{archive_name}"',
        f'ARCHIVE="$PACKAGE_DIR/{archive_name}"',
        1,
    )
    source = source.replace(
        "sha256sum -c SHA256SUMS.txt",
        "sha256sum --strict -c SHA256SUMS.txt",
        1,
    )

    if "RESTORE-PREFLIGHT.py" not in source:
        marker = f'ARCHIVE="$PACKAGE_DIR/{archive_name}"'
        if marker not in source:
            raise ValueError("Old guided launcher not suitable: path of the archive not found")
        block = marker + r'''
if [[ ! -f "$INFO_DIR/RESTORE-PREFLIGHT.py" || -L "$INFO_DIR/RESTORE-PREFLIGHT.py" ]]; then
  echo "Pre-check RESTORE-PREFLIGHT.py missing or symbolic link; extraction refused." >&2
  exit 2
fi
case "$ARCHIVE" in
  *.tar.zst) PREFLIGHT_CODEC="zstd" ;;
  *.tar.xz) PREFLIGHT_CODEC="xz" ;;
  *) echo "Unknown archive format." >&2; exit 2 ;;
esac
python3 "$INFO_DIR/RESTORE-PREFLIGHT.py" "$ARCHIVE" "$PREFLIGHT_CODEC"
'''
        source = source.replace(marker, block, 1)
    source = source.replace(
        '[[ ! -f "$HERE/RESTORE-PREFLIGHT.py" || -L "$HERE/RESTORE-PREFLIGHT.py" ]]',
        '[[ ! -f "$INFO_DIR/RESTORE-PREFLIGHT.py" || -L "$INFO_DIR/RESTORE-PREFLIGHT.py" ]]',
    )
    source = source.replace(
        'python3 "$HERE/RESTORE-PREFLIGHT.py"',
        'python3 "$INFO_DIR/RESTORE-PREFLIGHT.py"',
    )
    if 'ARCHIVE="$HERE/' in source:
        source = source.replace(
            f'ARCHIVE="$HERE/{archive_name}"',
            f'ARCHIVE="$PACKAGE_DIR/{archive_name}"',
            1,
        )
    if "INFO_DIR=" not in source or 'ARCHIVE="$PACKAGE_DIR/' not in source:
        raise ValueError("The old launcher cannot be adapted to the new RESTORE-INFO folder")
    guided_path.write_text(source, encoding="utf-8")
    guided_path.chmod(0o755)


def retrofit_existing_package(directory: Path, stamp: str) -> list[str]:
    """Convert a legacy package to the one-path Remote Desktop menu."""
    directory=Path(directory)
    info_dir=directory/"RESTORE-INFO"

    # Every check comes first: a refused package stays exactly as it was.
    summary_path=info_dir/"manifest-summary.json"
    legacy_summary=directory/"manifest-summary.json"
    found=summary_path if summary_path.is_file() else legacy_summary
    if not found.is_file():
        raise FileNotFoundError("manifest-summary.json is missing")
    summary=json.loads(found.read_text(encoding="utf-8"))
    if ((directory/"INCOMPLETE.txt").exists() or summary.get("status")=="incomplete"
            or summary.get("complete") is False or summary.get("verified") is False):
        # New launchers and sums would make an unfinished package look sound.
        raise ValueError("This package is marked as incomplete: it cannot be converted, only created again.")

    archive_name=Path(summary.get("archive","")).name
    if not archive_name:
        candidates=sorted(directory.glob("mint-migration.tar.*"))
        if len(candidates)!=1:
            raise ValueError("Migration archive not found or ambiguous")
        archive_name=candidates[0].name
    archive_path=directory/archive_name
    if not archive_path.is_file() or archive_path.is_symlink():
        raise FileNotFoundError(archive_path)

    expected_hash=str(summary.get("sha256","")).lower()
    if not re.fullmatch(r"[0-9a-f]{64}",expected_hash):
        raise ValueError("SHA-256 of the archive missing from the manifest")
    hasher=hashlib.sha256()
    with archive_path.open("rb") as stream:
        for chunk in iter(lambda:stream.read(4*1024*1024),b""):
            hasher.update(chunk)
    archive_hash=hasher.hexdigest()
    if archive_hash!=expected_hash:
        raise ValueError("The archive does not match the SHA-256 of the manifest; package unchanged")

    info_dir.mkdir(exist_ok=True)
    if found is legacy_summary:
        shutil.move(str(legacy_summary),str(summary_path))

    # Legacy local-merge scripts are deliberately removed from the visible
    # package. A new menu never offers home/system overwrite, even for an old
    # archive. The source TAR remains intact and can be examined by the RDM flow.
    for old in (directory/"RESTORE-GUIDED.sh",info_dir/"RESTORE-GUIDED.sh"):
        if old.is_file() and not old.is_symlink():
            old.unlink()
    old_launcher=directory/"RESTORE.sh"
    if old_launcher.is_file() and not old_launcher.is_symlink():
        # It is replaced below by the new non-destructive menu.
        pass

    sidecars=(
        "COPY_WARNINGS.json","README.txt","RESTORE-GUIDE.md",
        "CHATGPT-RESTORE-PROMPT.md","RESTORE-CATALOG.json",
        "RESTORE-CATALOG.md","DESKTOP-COMMANDER-SETUP.md",
        "DESKTOP-COMMANDER-SETUP-PROMPT.md","RESTORE-CHATGPT.sh",
        "RESTORE-PREFLIGHT.py","SHA256SUMS.txt",
    )
    for name in sidecars:
        legacy=directory/name
        target=info_dir/name
        if legacy.is_file() and not target.exists():
            shutil.move(str(legacy),str(target))

    (directory/"RESTORE.sh").write_text(menu_script(),encoding="utf-8")
    (directory/"RESTORE.sh").chmod(0o755)
    (info_dir/"RESTORE-CHATGPT.sh").write_text(
        chatgpt_script(archive_name,stamp),encoding="utf-8")
    (info_dir/"RESTORE-CHATGPT.sh").chmod(0o755)
    (info_dir/"CHATGPT-RESTORE-PROMPT.md").write_text(
        prompt_file(),encoding="utf-8")
    (info_dir/"RESTORE-GUIDE.md").write_text(guide_file(),encoding="utf-8")
    legacy_catalog=restore_catalog.build_legacy_restore_catalog(summary,archive_name)
    (info_dir/"RESTORE-CATALOG.json").write_text(
        json.dumps(legacy_catalog,ensure_ascii=False,indent=2),encoding="utf-8")
    (info_dir/"RESTORE-CATALOG.md").write_text(
        restore_catalog.legacy_catalog_markdown(legacy_catalog),encoding="utf-8")
    (info_dir/"SOFTWARE-CATALOG.md").write_text(
        "# Software catalogue — older package\n\n"
        "This archive contains no detailed catalogue of the origins. "
        "After the extraction, identify the programs from the information of the "
        "manifest that is not sensitive and look for their official publishers. "
        "Never assume that a file or a program can be restored without "
        "checking where it comes from.\n",encoding="utf-8")
    (info_dir/"DESKTOP-COMMANDER-SETUP.md").write_text(
        restore_assistant.desktop_commander_setup_guide(),encoding="utf-8")
    (info_dir/"DESKTOP-COMMANDER-SETUP-PROMPT.md").write_text(
        restore_assistant.desktop_commander_setup_prompt(),encoding="utf-8")
    shutil.copy2(Path(__file__).with_name("restore_preflight.py"),
                 info_dir/"RESTORE-PREFLIGHT.py")
    (info_dir/"README.txt").write_text(
        quick_readme(summary.get("compression_label","Profile kept in the manifest"),
                     archive_name),encoding="utf-8")
    if not (info_dir/"NOT-INCLUDED.md").exists():
        (info_dir/"NOT-INCLUDED.md").write_text(
            "# What is not in the package\n\n"
            "This older package does not contain this list. Only some folders of the home "
            "folder were taken: compare with the old computer before erasing it.\n",
            encoding="utf-8")
    if not (info_dir/"COPY_WARNINGS.json").exists():
        (info_dir/"COPY_WARNINGS.json").write_text("[]\n",encoding="utf-8")

    scripts=(directory/"RESTORE.sh",info_dir/"RESTORE-CHATGPT.sh")
    for script in scripts:
        result=__import__("subprocess").run(
            ["bash","-n",str(script)],capture_output=True,text=True,check=False)
        if result.returncode:
            raise RuntimeError(f"Invalid script {script.name}: {result.stderr}")
    preflight_syntax=__import__("subprocess").run(
        [__import__("sys").executable,"-c",
         "import ast,pathlib,sys; ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))",
         str(info_dir/"RESTORE-PREFLIGHT.py")],
        capture_output=True,text=True,check=False)
    if preflight_syntax.returncode:
        raise RuntimeError("Invalid Python pre-check: "+preflight_syntax.stderr)

    (info_dir/"SHA256SUMS.txt").write_text(
        package_checksums(directory,archive_name,archive_hash),encoding="utf-8")
    return [
        "RESTORE.sh","RESTORE-INFO/RESTORE-CHATGPT.sh",
        "RESTORE-INFO/CHATGPT-RESTORE-PROMPT.md",
        "RESTORE-INFO/RESTORE-GUIDE.md",
        "RESTORE-INFO/RESTORE-CATALOG.json",
        "RESTORE-INFO/RESTORE-CATALOG.md",
        "RESTORE-INFO/SOFTWARE-CATALOG.md",
        "RESTORE-INFO/DESKTOP-COMMANDER-SETUP.md",
        "RESTORE-INFO/DESKTOP-COMMANDER-SETUP-PROMPT.md",
        "RESTORE-INFO/RESTORE-PREFLIGHT.py",
        "RESTORE-INFO/README.txt","RESTORE-INFO/SHA256SUMS.txt",
    ]


def package_checksums(directory: Path, archive_name: str, archive_sha256: str) -> str:
    """Hash every regular package file, with paths relative to RESTORE-INFO.

    Files in the package root are represented as ../name; all accompanying
    materials are named relative to RESTORE-INFO. This keeps the root tidy
    while allowing one standard sha256sum -c invocation from that directory.
    """
    directory = Path(directory)
    info_dir = directory / "RESTORE-INFO"
    if not info_dir.is_dir():
        raise RuntimeError("RESTORE-INFO must exist before the SHA-256 sums are created.")
    paths = sorted(
        (path for path in directory.rglob("*")
         if path.is_file() and not path.is_symlink()
         and path != info_dir / "SHA256SUMS.txt"),
        key=lambda path: path.as_posix(),
    )
    lines = []
    for path in paths:
        if path == directory / archive_name:
            digest = archive_sha256
        else:
            hasher = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    hasher.update(chunk)
            digest = hasher.hexdigest()
        try:
            relative = path.relative_to(info_dir)
        except ValueError:
            relative = Path("..") / path.relative_to(directory)
        lines.append(f"{digest}  {relative.as_posix()}")
    return "\n".join(lines) + "\n"
