import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import restore_assistant
import restore_package_tools


def wait_for_file(path, seconds=30):
    """The text of a file a background program writes, once it is there (a deadline, not a fixed pause)."""
    deadline = time.monotonic() + seconds
    while not path.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    return path.read_text()


class RestorePackageToolsTests(unittest.TestCase):
    def test_menu_offers_single_entry_point_gui_and_cli_fallback(self):
        script = restore_package_tools.menu_script()
        self.assertIn("RESTORE-INFO", script)
        self.assertIn("zenity --list --radiolist", script)
        self.assertIn("Reconstruction with ChatGPT", script)
        self.assertIn("Reconstruction with ChatGPT and Remote Desktop Commander", script)
        self.assertNotIn("Guided local restoration", script)
        self.assertNotIn("RESTORE-GUIDED.sh", script)
        self.assertIn("7) Quit", script)
        self.assertNotIn("rsync --delete", script)
        with tempfile.TemporaryDirectory(prefix="mint-mm-menu-") as temp:
            target = Path(temp)
            info = target / "RESTORE-INFO"
            info.mkdir()
            (info / "RESTORE-GUIDED.sh").write_text("#!/bin/sh\nexit 0\n")
            (info / "RESTORE-CHATGPT.sh").write_text("#!/bin/sh\nexit 0\n")
            for name, content in {
                "CHATGPT-RESTORE-PROMPT.md": "prompt",
                "RESTORE-PREFLIGHT.py": "#!/usr/bin/env python3\n",
                "RESTORE-GUIDE.md": "guide",
                "README.txt": "readme",
                "NOT-INCLUDED.md": "# list",
                "manifest-summary.json": "{}",
                "COPY_WARNINGS.json": json.dumps([
                    {"path": "/sample/waydroid", "error": "Binary attribute not kept (trusted.overlay.uuid)."},
                    {"path": "/sample/waydroid", "error": "Binary attribute not kept (user.inode_cache)."},
                ]),
                "RESTORE-CATALOG.json": "{}",
                "RESTORE-CATALOG.md": "# catalogue",
                "SOFTWARE-CATALOG.md": "# software",
                "DESKTOP-COMMANDER-SETUP.md": "# setup",
                "DESKTOP-COMMANDER-SETUP-PROMPT.md": "setup prompt",
            }.items():
                (info / name).write_text(content)
            (target / "mint-migration.tar.zst").write_bytes(b"archive")
            runner = target / "RESTORE.sh"
            runner.write_text(script)
            runner.chmod(0o755)
            archive_hash = hashlib.sha256((target / "mint-migration.tar.zst").read_bytes()).hexdigest()
            (info / "SHA256SUMS.txt").write_text(
                restore_package_tools.package_checksums(target, "mint-migration.tar.zst", archive_hash)
            )
            env = {**os.environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
            result = subprocess.run(
                ["bash", str(runner)], input="7\n", text=True,
                capture_output=True, check=False, env=env
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("No restoration started", result.stdout)
            self.assertIn("Copy warnings: 2.", result.stdout)
            self.assertIn("1 trusted.overlay.* attribute(s) not kept", result.stdout)
            self.assertIn("do not restore Waydroid as a whole", result.stdout)
            self.assertNotIn("/sample/waydroid", result.stdout)
            visible = {path.name for path in target.iterdir()}
            self.assertEqual(visible, {"RESTORE.sh", "RESTORE-INFO", "mint-migration.tar.zst"})

    def test_menu_zenity_gui_path_returns_selected_action(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-zenity-") as temp:
            root = Path(temp)
            info = root / "RESTORE-INFO"
            info.mkdir()
            (root / "mint-migration.tar.zst").write_bytes(b"archive")
            (root / "RESTORE.sh").write_text(restore_package_tools.menu_script())
            for name, content in {
                "RESTORE-GUIDED.sh": "#!/bin/sh\nexit 0\n",
                "RESTORE-CHATGPT.sh": "#!/bin/sh\nexit 0\n",
                "RESTORE-PREFLIGHT.py": "# preflight\n",
                "RESTORE-GUIDE.md": "guide",
                "CHATGPT-RESTORE-PROMPT.md": "prompt",
                "RESTORE-CATALOG.json": "{}",
                "RESTORE-CATALOG.md": "# catalog",
                "SOFTWARE-CATALOG.md": "# software",
                "DESKTOP-COMMANDER-SETUP.md": "setup",
                "DESKTOP-COMMANDER-SETUP-PROMPT.md": "setup prompt",
                "manifest-summary.json": "{}",
                "COPY_WARNINGS.json": "[]",
                "README.txt": "readme",
                "NOT-INCLUDED.md": "# list",
            }.items():
                (info / name).write_text(content)
            (info / "SHA256SUMS.txt").write_text(
                restore_package_tools.package_checksums(
                    root, "mint-migration.tar.zst",
                    hashlib.sha256((root / "mint-migration.tar.zst").read_bytes()).hexdigest()
                )
            )
            fake_bin = root / "bin"
            fake_bin.mkdir()
            zenity = fake_bin / "zenity"
            zenity.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> \"$ZENITY_LOG\"\n"
                "case \"$*\" in *--list*) printf 'quit\\n';; esac\n"
                "exit 0\n"
            )
            zenity.chmod(0o755)
            env = {
                **os.environ,
                "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                "DISPLAY": ":99",
                "WAYLAND_DISPLAY": "",
                "ZENITY_LOG": str(root / "zenity.log"),
            }
            result = subprocess.run(
                ["bash", str(root / "RESTORE.sh")],
                text=True, capture_output=True, check=False, env=env, timeout=30
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            log = (root / "zenity.log").read_text()
            self.assertIn("--info", log)
            self.assertIn("--list --radiolist", log)
            self.assertIn("--hide-column=2 --print-column=2", log)

    def test_chatgpt_launcher_has_no_privileged_system_copy(self):
        script = restore_package_tools.chatgpt_script(
            "mint-migration.tar.zst", "20261208-230000"
        )
        with tempfile.TemporaryDirectory(prefix="mint-mm-shell-") as temp:
            path = Path(temp) / "RESTORE-CHATGPT.sh"
            path.write_text(script)
            result = subprocess.run(
                ["bash", "-n", str(path)], capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sha256sum --strict -c SHA256SUMS.txt", script)
        self.assertIn('python3 "$INFO_DIR/RESTORE-PREFLIGHT.py" "$ARCHIVE" "$CODEC"', script)
        self.assertIn("RESTORE-PREFLIGHT.py", script)
        self.assertIn('PACKAGE_DIR="$(realpath -e -- "$INFO_DIR/..")"', script)
        self.assertIn('--json', script)
        self.assertIn('RESTORE-PREFLIGHT-RESULT.json', script)
        self.assertIn("--no-same-owner", script)
        self.assertIn("--acls --xattrs", script)
        self.assertIn("START-DESKTOP-COMMANDER.sh", script)
        self.assertNotIn("remote-linux.sh", script)
        self.assertIn("wl-copy", script)
        self.assertIn("https://chatgpt.com/apps/remote-desktop-commander", script)
        self.assertIn("DESKTOP-COMMANDER-SETUP-PROMPT.md", script)
        self.assertIn("NEW ChatGPT conversation", script)
        setup_prompt = restore_package_tools.restore_assistant.desktop_commander_setup_prompt()
        self.assertIn("allowedDirectories", setup_prompt)
        self.assertIn("bash __RESTORE_ROOT__/RESTORE-ASSISTANT-INFO/START-DESKTOP-COMMANDER.sh", setup_prompt)
        self.assertIn("Start no restore operation", setup_prompt)
        # sudo is only ever shown to the user, never run by the script.
        for line in script.splitlines():
            if "sudo " in line:
                self.assertTrue(line.strip().startswith('echo "'), line)
        self.assertNotIn("rsync", script)
        self.assertNotIn("--delete", script)

    def test_chatgpt_launcher_rejects_unsafe_names(self):
        with self.assertRaises(ValueError):
            restore_package_tools.chatgpt_script("../evil.tar.zst", "20261208")
        with self.assertRaises(ValueError):
            restore_package_tools.chatgpt_script("backup.tar.zst", "../../etc")

    def test_prompt_and_guide_explain_read_only_first_and_single_method(self):
        prompt = restore_package_tools.prompt_file()
        guide = restore_package_tools.guide_file()
        self.assertIn("No change is", prompt)
        self.assertIn("Never replace /etc", prompt)
        self.assertIn("AI provider", prompt)
        self.assertIn("asks for an explicit", prompt)
        self.assertIn("Config.Env", prompt)
        self.assertIn("allowedDirectories", prompt)
        self.assertIn("NOT block the terminal commands", prompt)
        self.assertIn("separate conversation", prompt)
        self.assertIn("only one restore method", guide)
        self.assertIn("reconstruction with ChatGPT", guide)
        self.assertNotIn("Guided local restoration", guide)
        self.assertIn("No global copy", prompt)
        self.assertIn("Remote Desktop Commander", guide)
        self.assertIn("RESTORE-INFO/", guide)
        self.assertIn("DESKTOP-COMMANDER-SETUP-PROMPT.md", guide)
        self.assertIn("a sandbox", guide)
        self.assertIn("go through its servers", guide)

    def test_package_checksums_cover_root_and_info_files_from_info_directory(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-sums-") as temp:
            root = Path(temp)
            info = root / "RESTORE-INFO"
            info.mkdir()
            archive_data = b"archive-data"
            (root / "mint-migration.tar.zst").write_bytes(archive_data)
            (root / "RESTORE.sh").write_text("#!/bin/sh\n")
            (info / "RESTORE-GUIDED.sh").write_text("#!/bin/sh\n")
            archive_hash = hashlib.sha256(archive_data).hexdigest()
            sums = restore_package_tools.package_checksums(
                root, "mint-migration.tar.zst", archive_hash
            )
            (info / "SHA256SUMS.txt").write_text(sums)
            check = subprocess.run(
                ["sha256sum", "--strict", "-c", "SHA256SUMS.txt"], cwd=info,
                capture_output=True, text=True
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            lines = sums.splitlines()
            self.assertEqual(len(lines), 3)
            self.assertIn("../RESTORE.sh", sums)
            self.assertIn("../mint-migration.tar.zst", sums)
            self.assertIn("RESTORE-GUIDED.sh", sums)

    def test_chatgpt_launcher_extracts_to_staging_and_prepares_prompt(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-chatgpt-flow-") as temp:
            root = Path(temp)
            home = root / "home"
            package = root / "package"
            home.mkdir()
            package.mkdir()
            info = package / "RESTORE-INFO"
            info.mkdir()
            stage = root / "source-stage"
            (stage / "migration").mkdir(parents=True)
            (stage / "migration" / "manifest.json").write_text('{"source":"test"}')
            (stage / "migration" / "data-roots.json").write_text("[]\n")
            (stage / "migration" / "restore.sh").write_text("#!/bin/sh\nexit 0\n")
            archive = package / "mint-migration.tar.zst"
            made = subprocess.run(
                ["tar", "--zstd", "-cf", str(archive), "-C", str(stage), "migration"],
                capture_output=True, text=True
            )
            self.assertEqual(made.returncode, 0, made.stderr)
            (info / "manifest-summary.json").write_text(json.dumps({"source_size": 100}))
            (info / "COPY_WARNINGS.json").write_text("[]")
            (info / "README.txt").write_text("test package")
            (info / "NOT-INCLUDED.md").write_text("# list")
            (info / "RESTORE-GUIDE.md").write_text(restore_package_tools.guide_file())
            (info / "CHATGPT-RESTORE-PROMPT.md").write_text(
                restore_package_tools.prompt_file()
            )
            (info / "RESTORE-PREFLIGHT.py").write_text(
                Path(restore_package_tools.__file__).with_name("restore_preflight.py").read_text()
            )
            (info / "RESTORE-CATALOG.json").write_text('{"catalog_level":"full"}')
            (info / "RESTORE-CATALOG.md").write_text("# Test catalog")
            (info / "SOFTWARE-CATALOG.md").write_text("# Test software")
            (info / "DESKTOP-COMMANDER-SETUP.md").write_text(
                restore_package_tools.restore_assistant.desktop_commander_setup_guide()
            )
            (info / "DESKTOP-COMMANDER-SETUP-PROMPT.md").write_text(
                restore_package_tools.restore_assistant.desktop_commander_setup_prompt()
            )
            (package / "RESTORE.sh").write_text("#!/bin/sh\\nexit 0\\n")
            (info / "RESTORE-GUIDED.sh").write_text("#!/bin/sh\\nexit 0\\n")
            launcher = info / "RESTORE-CHATGPT.sh"
            launcher.write_text(
                restore_package_tools.chatgpt_script(archive.name, "20261208-230000")
            )
            launcher.chmod(0o755)
            archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
            (info / "SHA256SUMS.txt").write_text(
                restore_package_tools.package_checksums(package, archive.name, archive_hash)
            )

            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            pgrep = fake_bin / "pgrep"
            pgrep.write_text("#!/bin/sh\nexit 1\n")
            terminal = fake_bin / "gnome-terminal"
            # Started in the background by the launcher and slow to open, as a real terminal is.
            terminal.write_text(
                "#!/bin/sh\nsleep 0.5\nprintf '%s\\n' \"$*\" > \"$REMOTE_TERMINAL_LOG.part\"\n"
                "mv \"$REMOTE_TERMINAL_LOG.part\" \"$REMOTE_TERMINAL_LOG\"\n"
            )
            clipboard = fake_bin / "wl-copy"
            clipboard.write_text(
                "#!/bin/sh\ncat > \"$CLIPBOARD_LOG\"\n"
            )
            opener = fake_bin / "xdg-open"
            opener.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$BROWSER_LOG\"\n"
            )
            for stub in (pgrep, terminal, clipboard, opener):
                stub.chmod(0o755)

            env = {
                **os.environ,
                "HOME": str(home),
                "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                "REMOTE_TERMINAL_LOG": str(root / "remote-terminal.log"),
                "CLIPBOARD_LOG": str(root / "clipboard.txt"),
                "BROWSER_LOG": str(root / "browser.log"),
            }
            result = subprocess.run(
                ["bash", str(launcher)], input=str(root) + "\n\n",
                text=True, capture_output=True, check=False, env=env, timeout=60
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("no data is applied to the system", result.stdout)
            extracted = list(root.glob("Mint-Restore-ChatGPT-20261208-230000-*"))
            self.assertEqual(len(extracted), 1)
            restored = extracted[0]
            self.assertTrue((restored / "migration" / "manifest.json").is_file())
            prompt_path = restored / "RESTORE-ASSISTANT-INFO" / "CHATGPT-RESTORE-PROMPT.md"
            prompt = prompt_path.read_text()
            self.assertIn(str(restored), prompt)
            self.assertTrue((prompt_path.parent / "RESTORE-GUIDE.md").is_file())
            self.assertTrue((prompt_path.parent / "manifest-summary.json").is_file())
            self.assertTrue((prompt_path.parent / "RESTORE-CATALOG.json").is_file())
            self.assertTrue((prompt_path.parent / "RESTORE-CATALOG.md").is_file())
            self.assertTrue((prompt_path.parent / "DESKTOP-COMMANDER-SETUP.md").is_file())
            preflight_result = json.loads(
                (prompt_path.parent / "RESTORE-PREFLIGHT-RESULT.json").read_text()
            )
            self.assertIn("members", preflight_result)
            self.assertEqual(preflight_result["external_symlinks"], 0)
            setup_prompt = (prompt_path.parent / "DESKTOP-COMMANDER-SETUP-PROMPT.md").read_text()
            self.assertIn(str(restored), setup_prompt)
            self.assertIn(str(home), setup_prompt)
            self.assertIn("START-DESKTOP-COMMANDER.sh", wait_for_file(root / "remote-terminal.log"))
            self.assertIn("chatgpt.com/apps/remote-desktop-commander", (root / "browser.log").read_text())
            clipboard_text = (root / "clipboard.txt").read_text()
            self.assertIn(str(restored), clipboard_text)
            self.assertIn("allowedDirectories", clipboard_text)
            self.assertIn("NEW ChatGPT conversation", result.stdout)



    def test_retrofit_reorganizes_legacy_package_and_preserves_archive(self):
        self._check_retrofit(with_warnings=True)

    def test_retrofit_creates_valid_copy_warnings_when_absent(self):
        self._check_retrofit(with_warnings=False)

    def _check_retrofit(self, with_warnings):
        with tempfile.TemporaryDirectory(prefix="mint-mm-retrofit-") as temp:
            package = Path(temp) / "Mint-Migration-test"
            package.mkdir()
            archive = package / "mint-migration.tar.zst"
            archive.write_bytes(b"stable-archive-bytes")
            archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
            (package / "RESTORE.sh").write_text(
                "#!/usr/bin/env bash\n"
                "set -Eeuo pipefail\n"
                "HERE=\"$(cd -- \"$(dirname -- \"$0\")\" && pwd)\"\n"
                "cd \"$HERE\"\n"
                "sha256sum -c SHA256SUMS.txt\n"
                "ARCHIVE=\"$HERE/mint-migration.tar.zst\"\n"
                "zstd -t \"$ARCHIVE\"\n"
                "sudo tar --zstd -xf \"$ARCHIVE\" -C \"$HOME\"\n"
                "echo old-guided\n"
            )
            (package / "RESTORE.sh").chmod(0o755)
            (package / "manifest-summary.json").write_text(json.dumps({
                "archive": str(archive),
                "sha256": archive_hash,
                "compression_label": "Standard — Zstandard",
            }))
            if with_warnings:
                (package / "COPY_WARNINGS.json").write_text("[]")
            (package / "README.txt").write_text("old readme")
            (package / "SHA256SUMS.txt").write_text("old-checksum-file\\n")
            old_archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
            changed = restore_package_tools.retrofit_existing_package(
                package, "20261208-210256"
            )
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), old_archive_hash)
            info = package / "RESTORE-INFO"
            self.assertIn("RESTORE.sh", changed)
            self.assertIn("RESTORE-INFO/RESTORE-CHATGPT.sh", changed)
            self.assertIn("RESTORE-INFO/SOFTWARE-CATALOG.md", changed)
            self.assertTrue((package / "RESTORE.sh").is_file())
            self.assertFalse((info / "RESTORE-GUIDED.sh").exists())
            self.assertFalse((package / "RESTORE-GUIDED.sh").exists())
            self.assertTrue((info / "RESTORE-CHATGPT.sh").is_file())
            self.assertTrue((info / "SOFTWARE-CATALOG.md").is_file())
            self.assertTrue((info / "SHA256SUMS.txt").is_file())
            self.assertFalse((package / "SHA256SUMS.txt").exists())
            legacy = json.loads((info / "RESTORE-CATALOG.json").read_text())
            self.assertEqual(legacy["catalog_level"], "summary-only")
            menu=(package/"RESTORE.sh").read_text()
            self.assertIn("Reconstruction with ChatGPT and Remote Desktop Commander",menu)
            self.assertNotIn("RESTORE-GUIDED.sh",menu)
            syntax = subprocess.run(
                ["bash", "-n", str(package / "RESTORE.sh")],
                capture_output=True, text=True
            )
            self.assertEqual(syntax.returncode, 0, syntax.stderr)
            check = subprocess.run(
                ["sha256sum", "--strict", "-c", "SHA256SUMS.txt"], cwd=info,
                capture_output=True, text=True
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            visible = {path.name for path in package.iterdir()}
            self.assertEqual(visible, {"RESTORE.sh", "RESTORE-INFO", "mint-migration.tar.zst"})
            # Files made with real line breaks (they had been written as \\n).
            self.assertEqual(json.loads((info / "COPY_WARNINGS.json").read_text()), [])
            catalog = (info / "SOFTWARE-CATALOG.md").read_text()
            self.assertTrue(catalog.startswith("# Software catalogue — older package\n\n"))
            self.assertNotIn("\\n", catalog)
            chatgpt = (info / "RESTORE-CHATGPT.sh").read_text()
            self.assertIn("available.\\n' ", chatgpt)
            self.assertNotIn("\\\\n", chatgpt)

    def test_migration_readme_uses_real_line_breaks(self):
        self.assertIn("\n", restore_assistant.migration_guide())
        self.assertNotIn("\\n", restore_assistant.migration_guide())

if __name__ == "__main__":
    unittest.main()
