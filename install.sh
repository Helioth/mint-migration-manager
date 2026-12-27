#!/usr/bin/env bash
# Adds Mint Migration Manager to the application menu of the current user. Nothing is installed system-wide.
set -euo pipefail

APP_DIR="$(dirname "$(readlink -f "$0")")"
PYTHON="/usr/bin/python3"
APPLICATIONS_DIR="$HOME/.local/share/applications"
DESKTOP_FILE="$APPLICATIONS_DIR/mint-migration-manager.desktop"

if ! command -v dpkg-query >/dev/null 2>&1; then
    echo "Note: this system does not use APT. Mint Migration Manager is made for Linux Mint, Ubuntu, Debian and the distributions built on them." >&2
fi
if [[ ! -x "$PYTHON" ]]; then
    echo "Python 3 was not found: sudo apt install python3" >&2
    exit 1
fi
missing=()
"$PYTHON" -c 'import gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk' 2>/dev/null ||
    missing+=(python3-gi gir1.2-gtk-3.0)
for item in zstd:zstd xz:xz-utils getfacl:acl git:git; do
    command -v "${item%%:*}" >/dev/null 2>&1 || missing+=("${item#*:}")
done
command -v pkexec >/dev/null 2>&1 || missing+=(pkexec)
if (( ${#missing[@]} )); then
    echo "Some packages are missing. Install them, then run this script again:" >&2
    echo "  sudo apt install ${missing[*]}" >&2
    exit 1
fi

mkdir -p "$APPLICATIONS_DIR"
cat > "$DESKTOP_FILE" <<EOT
[Desktop Entry]
Version=1.0
Type=Application
Name=Mint Migration Manager
GenericName=Move to another computer
Comment=Prepare the move of a Linux Mint computer to another one, and clean the current one
Exec="$PYTHON" "$APP_DIR/mint_migration_manager.py"
Icon=$APP_DIR/assets/mint-migration-manager.svg
Terminal=false
Categories=System;
StartupNotify=true
Keywords=Migration;Backup;Inventory;Cleanup;BleachBit;
EOT
chmod 0644 "$DESKTOP_FILE"
if command -v desktop-file-validate >/dev/null 2>&1; then
    desktop-file-validate "$DESKTOP_FILE"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPLICATIONS_DIR"
fi
echo "Menu entry installed: $DESKTOP_FILE"
echo "Start: $PYTHON \"$APP_DIR/mint_migration_manager.py\""
