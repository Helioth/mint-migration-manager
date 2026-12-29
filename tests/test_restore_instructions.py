"""The restore prompt's commands for Docker volumes, the dconf rollback and
Flatpak remotes, checked against what the package really contains."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import engine
import restore_assistant

PROMPT = restore_assistant.chatgpt_restore_prompt()


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


class BleachBitTests(unittest.TestCase):
    def test_the_prompt_and_the_guide_name_the_package_to_install(self):
        """The repositories of Linux Mint 22 and 27 have a version that the Cleanup tab refuses."""
        for name, document in (("prompt", PROMPT), ("guide", restore_assistant.restore_guide())):
            with self.subTest(document=name):
                text = flat(document)
                for expected in ("https://www.bleachbit.org/download/linux", "not the AppImage",
                                 "if Linux Mint 27 is not in the list", "the package for Ubuntu 26.04"):
                    self.assertIn(expected, text)


class DockerVolumePathTests(unittest.TestCase):
    def test_the_volume_path_is_the_one_after_the_bar_in_volumes_txt(self):
        text = flat(PROMPT)
        self.assertIn("VOLUME_PATH is the path written after “| ” on the line of the volume in "
                      "docker/volumes.txt, as it is", text)
        self.assertNotIn("followed by the name of the volume and /_data", text)
        self.assertIn("sudo cp -a EMPTY_FOLDER/VOLUME_PATH/. to the Mountpoint", text)

    def test_the_instruction_applied_literally_extracts_the_volume_on_the_first_try(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-dk1-") as temp:
            root = Path(temp)
            stage = root / "stage"
            data = stage / "var/lib/docker/volumes/base/_data/db"
            data.mkdir(parents=True)
            (data / "a.txt").write_text("hello\n")
            (stage / "migration/docker").mkdir(parents=True)
            # Written by engine.export_docker: "NAME|archive path of the mount point".
            (stage / "migration/docker/volumes.txt").write_text("base|var/lib/docker/volumes/base/_data\n")
            archive = root / "mint-migration.tar.zst"
            subprocess.run(["tar", "--zstd", "-cf", str(archive), "-C", str(stage), "migration", "var"], check=True)
            name, chemin = (stage / "migration/docker/volumes.txt").read_text().strip().split("|")
            empty = root / "empty"
            empty.mkdir()
            done = subprocess.run(["tar", "--zstd", "--warning=no-unknown-keyword", "-xpf", str(archive),
                                   "-C", str(empty), chemin], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((empty / chemin / "db/a.txt").read_text(), "hello\n")
            # The 0.7.0 wording (archive_path + name + /_data) named a member that does not exist.
            old = subprocess.run(["tar", "--zstd", "-xpf", str(archive), "-C", str(empty), f"{chemin}/{name}/_data"],
                                 capture_output=True, text=True)
            self.assertNotEqual(old.returncode, 0)


class DconfRollbackTests(unittest.TestCase):
    def test_the_rollback_says_how_to_apply_it_reset_then_load_at_the_same_path(self):
        lines = [line.strip() for line in PROMPT.splitlines()]
        dump = lines.index("1. save the target: dconf dump /org/x/editor/ > rollback.dconf.")
        reset = lines.index("dconf reset -f /org/x/editor/")
        load = lines.index("dconf load /org/x/editor/ < rollback.dconf")
        self.assertLess(dump, reset)
        self.assertEqual(load, reset + 1)
        self.assertIn("never load it with dconf load /", flat(PROMPT))


class FlatpakRemoteTests(unittest.TestCase):
    def test_a_remote_is_re_added_with_its_key_never_with_its_address_alone(self):
        lines = [line.strip() for line in PROMPT.splitlines()]
        self.assertIn("flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo",
                      lines)
        self.assertIn("flatpak remote-add --if-not-exists --gpg-import=migration/packages/flatpak-remote-keys/"
                      "NAME.trustedkeys.gpg NAME ADDRESS", lines)
        text = flat(PROMPT)
        self.assertNotIn("flatpak remote-add --if-not-exists NAME ADDRESS", text)
        self.assertIn("Never disable the GPG check", text)
        self.assertIn("flatpak remote-ls NAME", text)

    def test_the_remote_list_has_three_columns(self):
        """--show-details made flatpak ignore --columns and write 12 columns."""
        source = Path(engine.__file__).read_text(encoding="utf-8")
        call = re.search(r'flatpak_remotes=query\(failures,"[^"]*",(\[[^\]]*\])', source).group(1)
        self.assertEqual(call, '["flatpak","remotes","--columns=name,url,options"]')

    def test_each_remote_public_key_is_copied_from_its_installation(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-fp1-") as temp:
            root = Path(temp)
            system, user, out = root / "system", root / "user", root / "packages/flatpak-remote-keys"
            system.mkdir()
            user.mkdir()
            (system / "flathub.trustedkeys.gpg").write_bytes(b"system key")
            (user / "flathub.trustedkeys.gpg").write_bytes(b"user key")
            (user / "beta.trustedkeys.gpg").write_bytes(b"beta key")
            (system / "lien.trustedkeys.gpg").symlink_to(system / "flathub.trustedkeys.gpg")
            rows = ["flathub\thttps://dl.flathub.org/repo/\tsystem", "beta\thttps://example.org/beta/\tuser",
                    "lien\thttps://example.org/\tsystem", "../etc\thttps://example.org/\tsystem",
                    "absent\thttps://example.org/\tsystem"]
            copied = engine.copy_flatpak_remote_keys(out, rows, {"system": system, "user": user})
            self.assertEqual(copied, ["flathub", "beta"])
            self.assertEqual((out / "flathub.trustedkeys.gpg").read_bytes(), b"system key")
            self.assertEqual((out / "beta.trustedkeys.gpg").read_bytes(), b"beta key")
            self.assertEqual(sorted(os.listdir(out)), ["beta.trustedkeys.gpg", "flathub.trustedkeys.gpg"])


if __name__ == "__main__":
    unittest.main()
