"""What is taken, what is left out and why: home, system configuration, APT."""
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import apt_profile
import engine
import privileged_archive
import restore_assistant
import restore_catalog
import software_discovery
import system_collector
import system_profile
from exclusion_policy import ExclusionPolicy, vscode_obsolete_extensions

SECRET = "Secret-That-Must-Not-Leak"


class Folder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()

    def write(self, relative, text="x", base=None, mode=None):
        path = (base or self.home) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        if mode is not None:
            path.chmod(mode)
        return path

    def archive(self, roots=None, **options):
        """(result, absolute names) of a real archive of the synthetic home."""
        stage, target = self.root / "stage", self.root / "out"
        (stage / "migration").mkdir(parents=True)
        target.mkdir()
        found = privileged_archive.create_archive(
            stage, roots or [str(self.home)], target / "a.tar.zst", target / "COPY_WARNINGS.json",
            home=str(self.home), **options)
        with self.opened(target / "a.tar.zst") as tar:
            return found, {"/" + name for name in tar.getnames()}

    def opened(self, archive):
        plain = archive.with_suffix("")
        with open(plain, "wb") as output:
            subprocess.run(["zstd", "-dc", str(archive)], stdout=output, check=True)
        return tarfile.open(plain)


class ExclusionTests(Folder):
    REAL = (
        "Documents/target/plan.odt", "Documents/build/plan.odt", "Documents/Cache/photo.jpg",
        "Documents/venv/notes.txt", "Documents/node_modules/readme.txt", "Documents/logs/2020.log",
        "Projects/a/dist/deliverable.zip", "Projects/a/notes.tmp", "Projects/a/.cache/study.csv",
        ".wine/drive_c/Program Files/App/Cache/data.bin", ".vscode/extensions/a.b-2.0.0/node_modules/m/index.js",
    )
    REGENERABLE = {
        "Projects/js/node_modules": ("Projects/js/package.json", "node_modules/m/index.js"),
        "Projects/rs/target": ("Projects/rs/Cargo.toml", "target/debug/a"),
        "Projects/py/env": ("Projects/py/env/pyvenv.cfg", "env/lib/python3.12/site-packages/a-1.0.dist-info/METADATA"),
        "Projects/py/__pycache__": ("Projects/py/a.py", "__pycache__/a.cpython-312.pyc"),
        ".cache": (".cache/a", ".cache/b"),
        ".config/app/Cache": (".config/app/settings", "Cache/a"),
        ".local/share/Trash": (".local/share/x", "Trash/files/a"),
    }

    def fill(self):
        for name in self.REAL:
            self.write(name)
        for folder, (marker, inside) in self.REGENERABLE.items():
            self.write(marker)
            self.write(f"{folder}/{inside.split('/', 1)[1]}")
        self.write(".vscode/extensions/extensions.json", "[]")
        self.write(".vscode/extensions/.obsolete", "{}")

    def test_real_files_are_kept_and_only_proven_leftovers_are_not(self):
        """A bare folder name never excludes anything."""
        self.fill()
        policy = ExclusionPolicy(self.home)
        for name in self.REAL:
            path = self.home / name
            for folder in [path.parent, *path.parent.parents]:
                if folder == self.home:
                    break
                self.assertIsNone(policy.reason(folder), folder)
            self.assertIsNone(policy.file_reason(path), path)
        for folder in self.REGENERABLE:
            self.assertTrue(policy.reason(self.home / folder), folder)

    def test_everything_is_either_archived_or_named(self):
        """No silent loss: the union of both lists is the whole home."""
        self.fill()
        found, names = self.archive()
        left = [path for path, _reason in found["exclusions"]]
        for base, _folders, files in os.walk(self.home):
            for name in files:
                path = os.path.join(base, name)
                known = path in names or any(path.startswith(item + "/") or path == item for item in left)
                self.assertTrue(known, path)
        self.assertTrue(all(reason for _path, reason in found["exclusions"]))
        for name in self.REAL:
            self.assertIn(str(self.home / name), names)

    def test_raw_roots_are_never_filtered(self):
        self.write("volume/_data/node_modules/a")
        self.write("volume/_data/package.json")
        folder = self.home / "volume/_data/node_modules"
        self.assertTrue(ExclusionPolicy(self.home).reason(folder))
        self.assertIsNone(ExclusionPolicy(self.home, [self.home / "volume"]).reason(folder))

    def test_machine_identity_and_password_hashes_are_forbidden(self):
        for path in ("/etc/shadow", "/etc/gshadow", "/etc/shadow-", "/etc/machine-id",
                     "/etc/ssh/ssh_host_ed25519_key", "/etc/ssh/ssh_host_rsa_key.pub"):
            self.assertTrue(ExclusionPolicy.forbidden(path), path)
        for path in ("/etc/fstab", "/etc/netplan/90-x.yaml", str(self.home / "shadow"), "/etc/ssh/sshd_config"):
            self.assertFalse(ExclusionPolicy.forbidden(path), path)

    def test_obsolete_extension_needs_both_files_to_agree(self):
        base = self.home / ".vscode/extensions"
        for name in ("a.b-1.0.0", "a.b-2.0.0"):
            (base / name).mkdir(parents=True)
        self.write(".vscode/extensions/.obsolete", '{"a.b-1.0.0": true, "a.b-2.0.0": true}')
        self.assertEqual(vscode_obsolete_extensions(base), [])  # extensions.json absent
        self.write(".vscode/extensions/extensions.json", '[{"relativeLocation": "a.b-2.0.0"}]')
        self.assertEqual(vscode_obsolete_extensions(base), ["a.b-1.0.0"])


class HomeCoverageTests(Folder):
    def setUp(self):
        super().setUp()
        folders = {"DOCUMENTS": self.home / "Documents", "DOWNLOAD": self.home / "Downloads"}
        for patch in (mock.patch.object(engine, "HOME", self.home),
                      mock.patch.object(engine, "user_folders", return_value=folders)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_unknown_items_have_their_own_category_and_leftovers_a_reason(self):
        for name in (".wine/system.reg", ".paddleocr/model", "Misc/a.txt", "note.txt", "Documents/a", "Downloads/b",
                     ".cache/c", ".local/share/x/d", ".local/other/e"):
            self.write(name)
        roots, left = engine.other_home_entries()
        self.assertEqual({str(path.relative_to(self.home)) for path in roots},
                         {".wine", ".paddleocr", "Misc", "note.txt", ".local/other"})
        self.assertEqual([(Path(path).name, bool(reason)) for path, reason in left], [(".cache", True)])

    def test_selected_roots_cover_every_top_level_item(self):
        for name in (".wine/a", "Misc/a", "Documents/a", "Downloads/b", ".config/c", ".bash_history", ".cache/d"):
            self.write(name)
        options = {key: key in ("personal_data", "include_downloads", "other_home")
                   for key in engine.MIGRATION_OPTION_ORDER}
        roots = {str(path) for path in engine.backup_roots(options)}
        left = {path for path, _reason in engine.other_home_entries()[1]}
        for name in os.listdir(self.home):
            path = str(self.home / name)
            self.assertTrue(path in roots or path in left, name)

    def test_folder_linked_to_another_disk_is_taken_with_its_content(self):
        """~/Documents -> /other/disk/Documents used to disappear silently."""
        disk = self.root / "disk/Documents"
        self.write("letter.odt", base=disk)
        (self.home / "Documents").symlink_to(disk)
        options = {key: key == "personal_data" for key in engine.MIGRATION_OPTION_ORDER}
        self.assertIn(self.home / "Documents", engine.backup_roots(options))
        _found, names = self.archive([str(self.home / "Documents")])
        self.assertIn(str(self.home / "Documents/letter.odt"), names)

    def test_login_keyring_travels_and_the_restore_says_when_to_use_it(self):
        """Chrome's passwords and cookies are encrypted with the “Login” keyring."""
        self.write(".local/share/keyrings/login.keyring", "secret", mode=0o600)
        self.write(".local/share/keyrings/user.keystore", "secret", mode=0o600)
        self.write(".config/google-chrome/Default/Login Data", "db")
        options = {key: key == "personal_data" for key in engine.MIGRATION_OPTION_ORDER}
        self.assertIn(self.home / ".local/share", engine.backup_roots(options))
        _found, names = self.archive([str(self.home / ".local/share"), str(self.home / ".config")])
        self.assertIn(str(self.home / ".local/share/keyrings/login.keyring"), names)
        self.assertIn(str(self.home / ".config/google-chrome/Default/Login Data"), names)
        for text in (restore_assistant.chatgpt_restore_prompt(), restore_assistant.restore_guide()):
            self.assertIn("“Login” keyring", text)
            self.assertIn("~/.local/share/keyrings/", text)
            self.assertIn("same session password", text)
            self.assertRegex(text, r"(?i)before\s+opening Chrome")

    def test_unticked_category_and_left_out_items_are_listed(self):
        cache = {"entries": [], "left_out": [
            {"path": "/h/.cache", "reason": "cache", "bytes": 10 ** 8, "groups": ["other_home"], "taken_by": []},
            {"path": "/h/v/Cache", "reason": "cache", "bytes": 5 * 10 ** 7, "groups": [], "taken_by": ["docker_images"]}]}
        every = {key: True for key in engine.MIGRATION_OPTION_ORDER}
        self.assertEqual([item["path"] for item in engine.not_included(cache, every)], ["/h/.cache"])
        found = engine.not_included(cache, {**every, "docker_images": False})
        self.assertEqual([item["path"] for item in found],
                         [engine.MIGRATION_OPTION_LABELS["docker_images"], "/h/.cache", "/h/v/Cache"])
        text = engine.not_included_markdown(found)
        self.assertIn("unticked category", text)
        self.assertIn("/h/.cache", text)

    def test_other_disks_shares_and_portals(self):
        mounts = {"/": "ext4", "/media/x/USB": "vfat", "/mnt/nas": "cifs", "/run/user/1/doc": "fuse.portal",
                  "/root/.cache/doc": "fuse.portal", "/srv/portal": "fuse.portal"}
        found = {item["path"]: item["reason"] for item in engine.outside_home_items({}, mounts)}
        self.assertIn("other disk", found["/media/x/USB"])
        self.assertIn("network share", found["/mnt/nas"])
        self.assertFalse([path for path in found if "doc" in path or "portal" in path])

    def test_each_partition_is_counted_once(self):
        """A bind mount of a folder of the root partition was sized as the whole partition."""
        mounts = {"/": "ext4", "/mnt/x": "ext4", "/media/a": "ext4", "/media/b": "ext4", "/media/c": "btrfs"}
        sources = {"/": ("/dev/sda2", "/"), "/mnt/x": ("/dev/sda2", "/srv/scratch/x"),
                   "/media/a": ("/dev/sdb1", "/"), "/media/b": ("/dev/sdb1", "/"), "/media/c": ("/dev/sdc1", "/@data")}
        measured = []

        def du(paths, timeout=600):
            paths = list(paths)
            measured.extend(paths)
            return {path: 1048576 for path in paths}

        with mock.patch.object(engine, "allocated_sizes", du), \
                mock.patch.object(engine.os, "statvfs", side_effect=lambda point: os.statvfs_result(
                    (4096, 4096, 1000, 400, 400, 0, 0, 0, 0, 255))):
            found = {item["path"]: item for item in engine.outside_home_items({}, mounts, sources)}
        self.assertEqual(sorted(measured), ["/media/c", "/mnt/x"])
        self.assertEqual(found["/mnt/x"]["bytes"], 1048576)
        self.assertIn("bind mount or subvolume", found["/mnt/x"]["reason"])
        self.assertEqual(found["/media/a"]["bytes"], 600 * 4096)
        self.assertIsNone(found["/media/b"]["bytes"])
        self.assertIn("same partition as /media/a, already counted", found["/media/b"]["reason"])
        self.assertEqual(found["/media/c"]["bytes"], 1048576)


class LeftBehindTests(Folder):
    """Ollama models and Timeshift snapshots stay behind, named with their size."""

    def models(self, base, specs):
        """specs: (registry/namespace/model/tag, [(media type, content)])."""
        for relative, layers in specs:
            described = []
            for media, content in layers:
                digest = hashlib.sha256(content).hexdigest()
                self.write(f"blobs/sha256-{digest}", content, base)
                described.append({"mediaType": media, "digest": "sha256:" + digest, "size": len(content)})
            manifest = {"schemaVersion": 2, "config": described[0], "layers": described[1:]}
            self.write("manifests/" + relative, json.dumps(manifest), base)
        return base

    def test_models_are_named_from_the_manifests_when_the_server_does_not_answer(self):
        weights = ("application/vnd.ollama.image.model", b"W" * 5000)
        base = self.models(self.root / "models", [
            ("registry.ollama.ai/library/gemma3/4b", [("application/vnd.docker.container.image.v1+json", b"{}"),
                                                     weights]),
            ("registry.ollama.ai/library/gemma3/latest", [("application/vnd.docker.container.image.v1+json", b"{}"),
                                                         weights]),
            ("registry.ollama.ai/me/assistant/latest", [("application/vnd.docker.container.image.v1+json", b"[]"),
                                                        weights, ("application/vnd.ollama.image.system", b"S")]),
            ("hf.co/org/mini/q4", [("application/vnd.docker.container.image.v1+json", b"1"),
                                   ("application/vnd.ollama.image.model", b"M" * 100)])])
        self.write("manifests/registry.ollama.ai/library/broken/x", "{", base)
        found = engine.ollama_inventory(lambda: [], folders=[str(base)])
        names = [row.split("\t")[0] for row in found["rows"]]
        self.assertEqual(names, ["NAME", "gemma3:4b", "gemma3:latest", "hf.co/org/mini:q4", "me/assistant:latest"])
        self.assertIn("Ollama server not reachable", found["source"])
        self.assertEqual(found["modelfiles"], {})
        model = {item["name"]: item for item in found["models"]}
        manifest = (base / "manifests/registry.ollama.ai/library/gemma3/4b").read_bytes()
        self.assertEqual(model["gemma3:4b"]["bytes"], 5002)
        self.assertEqual(model["gemma3:4b"]["id"], hashlib.sha256(manifest).hexdigest()[:12])
        self.assertEqual(model["gemma3:4b"]["digest"], "sha256:" + hashlib.sha256(manifest).hexdigest())
        self.assertEqual(model["me/assistant:latest"]["same_weights_as"], ["gemma3:4b", "gemma3:latest"])
        blobs = sum(entry.stat().st_blocks * 512 for entry in (base / "blobs").iterdir())
        self.assertEqual(found["folders"], {str(base): {"models": 4, "bytes": blobs}})
        # The package lists and the catalogue name the four models.
        packages = {"ollama": found["rows"], "ollama_models": found["models"], "ollama_source": found["source"]}
        lists = self.root / "packages"
        lists.mkdir()
        engine.write_package_lists(lists, packages)
        self.assertEqual((lists / "ollama.txt").read_text(encoding="utf-8").split(), names[1:])
        saved = json.loads((lists / "ollama-models.json").read_text(encoding="utf-8"))
        self.assertEqual([item["digest"] for item in saved["models"]], [item["digest"] for item in found["models"]])
        catalog = restore_catalog.build_restore_catalog({"packages": packages})
        self.assertEqual([item["name"] for item in catalog["packages"]["ollama_models"]], names[1:])
        text = restore_catalog.catalog_markdown(catalog)
        self.assertIn("Ollama models (to be downloaded again): 4", text)
        self.assertIn(f"| gemma3:4b | 4.9 KB | {model['gemma3:4b']['id']} | {model['gemma3:4b']['digest']} |", text)

    def test_the_modelfile_of_each_model_is_kept_when_the_server_answers(self):
        """A model made with “ollama create” cannot be pulled again: its Modelfile rebuilds it."""
        asked = []

        def show(arguments, timeout):
            asked.append(arguments)
            return 0, f"# FROM {arguments[-1]}\nFROM /x/blobs/sha256-0\nSYSTEM court\n", ""

        listed = ["NAME ID SIZE MODIFIED", "me/assistant:latest 1234 3.3 GB 2 days ago", "qwen3:8b 5678 5.2 GB x"]
        found = engine.ollama_inventory(lambda: listed, show, folders=[])
        self.assertEqual(found["rows"], listed)
        self.assertEqual(asked, [["ollama", "show", "--modelfile", "me/assistant:latest"],
                                 ["ollama", "show", "--modelfile", "qwen3:8b"]])
        lists = self.root / "packages"
        lists.mkdir()
        engine.write_package_lists(lists, {"ollama": listed, "ollama_modelfiles": found["modelfiles"]})
        self.assertEqual((lists / "ollama.txt").read_text(encoding="utf-8"), "me/assistant:latest\nqwen3:8b\n")
        saved = json.loads((lists / "ollama-models.json").read_text(encoding="utf-8"))["models"]
        self.assertEqual([item["modelfile"] for item in saved],
                         ["ollama-modelfiles/me_assistant_latest.Modelfile", "ollama-modelfiles/qwen3_8b.Modelfile"])
        self.assertIn("SYSTEM court", (lists / saved[0]["modelfile"]).read_text(encoding="utf-8"))
        prompt = restore_assistant.chatgpt_restore_prompt()
        for text in ("packages/ollama.txt", "ollama pull", "ollama create", "packages/ollama-modelfiles/",
                     "same_weights_as"):
            self.assertIn(text, prompt)

    def test_model_folders_come_from_the_environment_the_service_and_the_defaults(self):
        for name in ("env", "unit", "system", "home/.ollama/models"):
            (self.root / name / "manifests").mkdir(parents=True)
        (self.root / "empty").mkdir()
        self.write("ollama.service.d/override.conf",
                   f'[Service]\nEnvironment="OLLAMA_HOST=0.0.0.0"\nEnvironment="OLLAMA_MODELS={self.root}/unit"\n',
                   self.root)
        found = engine.ollama_model_folders(
            self.root / "home", {"OLLAMA_MODELS": str(self.root / "env")},
            [str(self.root / "ollama.service.d"), str(self.root / "absent.service")],
            (str(self.root / "system"), str(self.root / "empty"), "~/.ollama/models", str(self.root / "env")))
        self.assertEqual(found, [str(self.root / name) for name in ("env", "unit", "system", "home/.ollama/models")])

    def test_snapshots_are_counted_and_sized_as_the_user(self):
        for name in ("2026-12-01_10-00-01", "2026-12-08_10-00-01"):
            self.write(f"timeshift/snapshots/{name}/localhost/etc/hostname", "x" * 9000, self.root)
        self.write("timeshift/snapshots/info.json", "{}", self.root)
        found = engine.timeshift_snapshots((str(self.root / "timeshift"), str(self.root / "absent")))
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["snapshots"], 2)
        self.assertGreaterEqual(found[0]["bytes"], 18000)
        self.assertFalse(found[0]["partial"])

    def test_models_and_snapshots_are_in_not_included_with_their_size(self):
        report = {"software_catalog": {}, "packages": {"ollama_folders": {"/srv/models": {"models": 32, "bytes": 7 * 2 ** 30}}},
                  "timeshift": [{"path": "/timeshift", "snapshots": 3, "bytes": None, "partial": False}]}
        with mock.patch.object(engine, "HOME", self.home), mock.patch.object(engine, "outside_home_items", return_value=[]), \
                mock.patch.object(engine, "command", return_value=(1, "", "")), \
                mock.patch.object(engine, "allocated_sizes", return_value={}) as du:
            cache = engine.build_migration_inventory(report)
        measured = [path for call in du.call_args_list for path in call.args[0]]
        self.assertFalse({"/srv/models", "/timeshift"} & set(measured))
        found = {item["path"]: item for item in engine.not_included(cache, {key: True for key in engine.MIGRATION_OPTION_ORDER})}
        self.assertEqual(found["/srv/models"]["bytes"], 7 * 2 ** 30)
        self.assertEqual(found["/srv/models"]["reason"], "Ollama models: 32 models, to be downloaded again "
                                                         "(list: migration/packages/ollama.txt)")
        self.assertIsNone(found["/timeshift"]["bytes"])
        self.assertIn("Timeshift snapshots of the old system (3): not migrated", found["/timeshift"]["reason"])
        self.assertIn("size not measured", found["/timeshift"]["reason"])
        text = engine.not_included_markdown(list(found.values()))
        self.assertIn("| /srv/models | 7.0 GB | Ollama models: 32 models", text)
        self.assertIn("| /timeshift | not measured | Timeshift snapshots", text)

    def test_small_items_are_grouped_by_reason_and_each_one_stays_in_the_file(self):
        """131 of 186 lines were under 1 MB."""
        items = ([{"path": "/h/big", "reason": "cache", "bytes": 5 * 2 ** 20}]
                 + [{"path": f"/h/c{index}", "reason": "cache", "bytes": 1000} for index in range(3)]
                 + [{"path": "/h/p/__pycache__", "reason": "compiled Python files", "bytes": 4000}])
        shown, groups = engine.split_small_not_included(items)
        self.assertEqual([item["path"] for item in shown], ["/h/big"])
        self.assertEqual([(group["reason"], group["count"], group["bytes"]) for group in groups],
                         [("compiled Python files", 1, 4000), ("cache", 3, 3000)])
        text = engine.not_included_markdown(items)
        self.assertIn("| 3 small items (less than 1 MB each) | 2.9 KB | cache |", text)
        self.assertIn("| 1 small item (less than 1 MB each) | 3.9 KB | compiled Python files |", text)
        for item in items[1:]:
            self.assertIn(f"- `{item['path']}`: ", text)


class SystemReferenceTests(Folder):
    def setUp(self):
        super().setUp()
        self.system = self.root / "system"

        def put(path, text="x", mode=None):
            self.write(path.lstrip("/"), text, self.system, mode)

        put("/etc/netplan/90-wifi.yaml", f'password: "{SECRET}"', 0o600)
        put("/etc/fstab", "//nas/x /mnt/x cifs credentials=/root/.smb-nas,uid=1000 0 0\n"
                          "#//old/x /mnt/y cifs credentials=/root/.old 0 0\n")
        put("/root/.smb-nas", f"password={SECRET}", 0o600)
        put("/root/.old", SECRET)
        put("/etc/apt/sources.list.d/a.list", "deb [signed-by=/usr/share/keyrings/a.gpg] https://a.example stable main\n")
        put("/usr/share/keyrings/a.gpg")
        put("/usr/share/keyrings/unused.gpg")
        put("/etc/apt/auth.conf.d/a.conf", f"machine a.example login me password {SECRET}", 0o600)
        for path in ("/etc/shadow", "/etc/gshadow", "/etc/machine-id", "/etc/ssh/ssh_host_rsa_key",
                     "/etc/security/opasswd"):
            put(path, SECRET)
        put("/etc/sysctl.d/99-local.conf")
        put("/etc/udev/rules.d/99-mine.rules")
        put("/etc/changed.conf", "new")
        put("/etc/same.conf", "same")
        put("/usr/local/bin/my-script", "#!/bin/sh\n")
        put("/usr/local/bin/binary", b"\x7fELF" + b"0" * 50)

        def digest(text):
            return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()

        put("/var/lib/dpkg/status", "Package: p\nStatus: install ok installed\nConffiles:\n"
            f" /etc/changed.conf {digest('old')}\n /etc/same.conf {digest('same')}\n\n")
        put("/var/lib/dpkg/info/p.list", "/etc/changed.conf\n/etc/same.conf\n")
        self.found = system_collector.collect("alice", "/home/alice", self.system)
        self.items = {item["path"]: item for item in self.found["items"]}

    def test_network_mounts_and_apt_material_are_present(self):
        for path, category in (("/etc/netplan/90-wifi.yaml", "network"), ("/etc/fstab", "mounts"),
                               ("/root/.smb-nas", "mounts"), ("/etc/apt/sources.list.d/a.list", "apt"),
                               ("/usr/share/keyrings/a.gpg", "apt"), ("/etc/apt/auth.conf.d/a.conf", "apt"),
                               ("/etc/sysctl.d/99-local.conf", "added"), ("/etc/udev/rules.d/99-mine.rules", "added"),
                               ("/etc/changed.conf", "modified"), ("/usr/local/bin/my-script", "local")):
            self.assertEqual(self.items[path]["category"], category, path)
        self.assertEqual(self.items["/etc/netplan/90-wifi.yaml"]["mode"], "0600")

    def test_identity_unchanged_and_unrelated_files_are_absent(self):
        for path in ("/etc/shadow", "/etc/gshadow", "/etc/machine-id", "/etc/ssh/ssh_host_rsa_key",
                     "/etc/security/opasswd", "/etc/same.conf", "/usr/share/keyrings/unused.gpg", "/root/.old",
                     "/usr/local/bin/binary"):
            self.assertNotIn(path, self.items)
        self.assertIn("/usr/local/bin/binary", [item["path"] for item in self.found["not_copied"]])

    def test_no_value_leaves_the_files(self):
        self.assertNotIn(SECRET, json.dumps(self.found))

    def test_reference_is_archived_with_modes_and_index(self):
        stage, target = self.root / "stage", self.root / "out"
        (stage / "migration").mkdir(parents=True)
        target.mkdir()
        real = system_collector.collect
        with mock.patch.object(privileged_archive.system_collector, "collect",
                               side_effect=lambda user, home, root: real(user, home, self.system)), \
                mock.patch.object(privileged_archive, "add_path", side_effect=self._from_system(privileged_archive.add_path)):
            privileged_archive.create_archive(
                stage, [], target / "a.tar.zst", target / "COPY_WARNINGS.json",
                system_reference={"user": "alice", "home": "/home/alice"})
        with self.opened(target / "a.tar.zst") as tar:
            member = tar.getmember("migration/system-config/files/etc/netplan/90-wifi.yaml")
            index = json.load(tar.extractfile("migration/system-config/INDEX.json"))
        self.assertEqual(stat.S_IMODE(member.mode), 0o600)
        self.assertIn("/etc/fstab", [item["path"] for item in index["items"]])
        self.assertNotIn(SECRET, json.dumps(index))
        self.assertNotIn(SECRET, (target / "COPY_WARNINGS.json").read_text())

    def _from_system(self, add_path):
        """The synthetic system stands for “/”."""
        def add(tar, source, archive_name, warnings):
            text = str(source)
            if archive_name.startswith("migration/system-config/files/"):
                source = Path(str(self.system) + text)
            return add_path(tar, source, archive_name, warnings)
        return add


class AptProfileTests(Folder):
    def packages(self, **needs):
        return {name.replace("_", "-"): {"version": "1", "priority": "optional", "architecture": "amd64",
                                         "held": False, "needs": list(items)} for name, items in needs.items()}

    def test_kernels_base_and_added_software_are_separated(self):
        packages = self.packages(mint_meta_core=["base-lib"], base_lib=[], gimp=["gimp-data"], gimp_data=[], doubt=[])
        packages["linux-image-6.8.0-45-generic"] = {**packages["doubt"]}
        packages["linux-generic"] = {**packages["doubt"]}
        split = apt_profile.split_packages(list(packages), packages)
        self.assertEqual(split["added"], ["doubt", "gimp"])
        self.assertEqual(split["dependencies"], ["gimp-data"])
        self.assertEqual(split["kernels"], ["linux-generic", "linux-image-6.8.0-45-generic"])
        self.assertEqual(split["mint_base"], ["mint-meta-core"])

    def test_debian_kernels_and_repositories_are_recognised(self):
        packages = self.packages(gimp=[])
        for name in ("linux-image-6.12.48+deb13-amd64", "linux-image-6.1.0-18-amd64", "linux-image-amd64"):
            packages[name] = {**packages["gimp"]}
        split = apt_profile.split_packages(list(packages), packages)
        self.assertEqual((split["added"], len(split["kernels"])), (["gimp"], 3))
        sources = (" 500 http://deb.example/debian trixie/main amd64 Packages\n"
                   "     release v=13.0,o=Debian,a=stable,n=trixie,l=Debian,c=main,b=amd64\n"
                   " 500 https://other.example stable/main amd64 Packages\n"
                   "     release o=Other,a=stable,n=stable,c=main,b=amd64\n")
        self.assertEqual(apt_profile.distribution_sources(sources), {"http://deb.example/debian trixie/main"})

    def test_installer_record_defines_the_base_when_present(self):
        path = self.root / "initial-status.gz"
        with gzip.open(path, "wt") as stream:
            stream.write("Package: base-lib\nStatus: x\n\nPackage: gimp\n")
        initial = apt_profile.initial_packages(path)
        packages = self.packages(base_lib=[], gimp=[], addition=[])
        self.assertEqual(apt_profile.split_packages(list(packages), packages, initial)["added"], ["addition"])
        self.assertIsNone(apt_profile.initial_packages(self.root / "none.gz"))

    def test_package_without_repository_is_marked_as_local(self):
        policy = apt_profile.parse_policy(
            "a:\n  Installed: 1\n  Candidate: 1\n  Version table:\n *** 1 100\n        100 /var/lib/dpkg/status\n"
            "b:\n  Installed: 1\n  Candidate: 1\n  Version table:\n *** 1 500\n"
            f"        500 https://me:{SECRET}@b.example stable/main amd64 Packages\n        100 /var/lib/dpkg/status\n")
        self.assertEqual(policy["a"]["offered_by"], [])
        self.assertEqual(policy["b"]["installed_from"], ["https://***@b.example stable/main"])

    MS = "https://packages.microsoft.example/ubuntu/22.04/prod jammy/main"
    UBUNTU = "http://mirror.example/ubuntu noble/main"
    SOURCES = (" 100 /var/lib/dpkg/status\n     release a=now\n"
               f" 500 {MS.split()[0]} jammy/main amd64 Packages\n"
               "     release o=microsoft-ubuntu-jammy-prod jammy,a=jammy,n=jammy,c=main,b=amd64\n"
               "     origin packages.microsoft.example\n"
               f" 500 {UBUNTU.split()[0]} noble/main amd64 Packages\n"
               "     release v=24.04,o=Ubuntu,a=noble,n=noble,l=Ubuntu,c=main,b=amd64\n"
               "     origin mirror.example\n")

    @staticmethod
    def policy(name, version, *sources, installed=True):
        lines = [f"{name}:", f"  Installed: {version}", f"  Candidate: {version}", "  Version table:",
                 f" {'***' if installed else '   '} {version} 500"]
        lines += [f"        500 {source} amd64 Packages" for source in sources]
        return "\n".join(lines + ["        100 /var/lib/dpkg/status", ""])

    def fake_apt(self, listing, policies, versions=None, homepages=None):
        def run(arguments, timeout=60):
            if arguments[:2] == ["dpkg", "--print-architecture"]:
                return "amd64\n"
            if arguments[:2] == ["dpkg", "--print-foreign-architectures"]:
                return "i386\n"
            if arguments[0] == "dpkg-query":
                return "".join("\x01".join([name, "amd64", "ii ", (versions or {}).get(name, "1"), priority, "",
                                             needs, "", (homepages or {}).get(name, "")]) + "\x02"
                               for name, priority, needs in listing)
            if arguments[:2] == ["apt-mark", "showmanual"]:
                return "\n".join(name for name, _, _ in listing)
            if arguments == ["apt-cache", "policy"]:
                return self.SOURCES
            if arguments[:2] == ["apt-cache", "policy"]:
                return "".join(policies[name] for name in arguments[2:] if name in policies)
            return None
        return mock.patch.multiple(apt_profile, _run=run, initial_packages=lambda *a: None)

    def test_priority_never_makes_a_third_party_package_part_of_mint(self):
        """dotnet-sdk-7.0 says “standard” but comes from Microsoft."""
        listing = [("mint-meta-core", "optional", "bash"), ("bash", "required", ""), ("coreutils", "required", ""),
                   ("dotnet-sdk-7.0", "standard", ""), ("local-tool", "standard", ""), ("gimp", "optional", "")]
        policies = {"mint-meta-core": self.policy("mint-meta-core", "1", self.UBUNTU),
                    "bash": self.policy("bash", "1", self.UBUNTU), "coreutils": self.policy("coreutils", "1", self.UBUNTU),
                    "dotnet-sdk-7.0": self.policy("dotnet-sdk-7.0", "1", self.MS),
                    "local-tool": self.policy("local-tool", "1"), "gimp": self.policy("gimp", "1", self.UBUNTU)}
        with self.fake_apt(listing, policies):
            profile = apt_profile.capture()
        added = {item["name"]: item for item in profile["added"]}
        self.assertEqual(sorted(added), ["dotnet-sdk-7.0", "gimp", "local-tool"])
        self.assertEqual(added["dotnet-sdk-7.0"]["origin"], self.MS)
        self.assertEqual([item["name"] for item in profile["local_debs"]], ["local-tool"])
        self.assertEqual(apt_profile.distribution_sources(self.SOURCES), {self.UBUNTU})

    def test_without_origins_the_old_rule_still_applies(self):
        listing = [("bash", "required", ""), ("gimp", "optional", "")]
        with self.fake_apt(listing, {}):
            profile = apt_profile.capture()
        self.assertFalse(profile["origins_known"])
        self.assertEqual([item["name"] for item in profile["added"]], ["gimp"])

    @staticmethod
    def table(name, installed, *offers):
        """apt-cache policy of a package: the installed version from dpkg, then (version, source) offers."""
        lines = [f"{name}:", f"  Installed: {installed}", f"  Candidate: {installed}", "  Version table:",
                 f" *** {installed} 100", "        100 /var/lib/dpkg/status"]
        for version, source in offers:
            lines += [f"     {version} 500", f"        500 {source} amd64 Packages"]
        return "\n".join(lines + [""])

    def test_repository_versions_are_read(self):
        policy = apt_profile.parse_policy(self.table("bleachbit", "6.0.6-0", ("4.6.0-3", self.UBUNTU)))
        self.assertEqual(policy["bleachbit"]["repository_versions"], ["4.6.0-3"])
        self.assertEqual(policy["bleachbit"]["installed_from"], [])

    @unittest.skipUnless(shutil.which("dpkg"), "dpkg absent")
    def test_package_newer_than_its_repository_is_named_with_where_it_came_from(self):
        """BleachBit 6.0.6 from its publisher, 4.6.0 in Ubuntu: the repository would go back to 4.6.0."""
        listing = [("bleachbit", "optional", ""), ("tool", "optional", ""), ("samba", "optional", "")]
        versions = {"bleachbit": "6.0.6-0", "tool": "1:2.0-1", "samba": "2:4.19.5+dfsg-4ubuntu9.10"}
        policies = {"bleachbit": self.table("bleachbit", "6.0.6-0", ("4.6.0-3", self.UBUNTU)),
                    "tool": self.table("tool", "1:2.0-1", ("1:1.5-2", self.UBUNTU), ("1:1.9-1", self.MS)),
                    "samba": self.table("samba", versions["samba"], ("2:4.19.5+dfsg-4ubuntu9.12", self.UBUNTU))}
        with self.fake_apt(listing, policies, versions, {"bleachbit": "https://www.bleachbit.org"}):
            profile = apt_profile.capture()
        rows = {item["name"]: item for item in profile["added"]}
        self.assertTrue(rows["bleachbit"]["newer_than_repository"])
        self.assertEqual(rows["bleachbit"]["repository_version"], "4.6.0-3")
        self.assertEqual(rows["tool"]["repository_version"], "1:1.9-1")
        self.assertFalse(rows["samba"]["newer_than_repository"])  # an update waits: not newer
        names = ["bleachbit", "tool", "samba"]
        catalog = {"items": [{"installer_kind": "apt", "name": name, "status": "x"} for name in names]}
        found = {item["name"]: item["status"] for item in apt_profile.annotate_catalog(catalog, profile)["items"]}
        self.assertTrue(found["bleachbit"].startswith(
            "more recent than the repository: 6.0.6 installed, 4.6.0 in the repository; downloaded from the publisher "
            "(https://www.bleachbit.org): install this version again from that site"))
        self.assertIn("refuses the BleachBit line with an older version", found["bleachbit"])
        self.assertIn("2.0 installed, 1.9 in the repository; downloaded by hand", found["tool"])
        self.assertEqual(found["samba"], "installed version absent from the repository: the version of the repository will be installed")
        text = "\n".join(engine.added_software_markdown(profile))
        self.assertIn("**More recent than the repository: the repository would install an older version**", text)
        self.assertIn("- bleachbit: more recent than the repository: 6.0.6 installed, 4.6.0 in the repository", text)
        self.assertIn("- samba 2:4.19.5+dfsg-4ubuntu9.10", text.split("update waiting")[1])
        self.assertNotIn("bleachbit", text.split("update waiting")[1])
        prompt, guide = restore_assistant.chatgpt_restore_prompt(), restore_assistant.restore_guide()
        for text in (" ".join(prompt.split()), " ".join(guide.split())):
            self.assertIn("more recent than the repository", text)
            self.assertIn("BEFORE using the cleanup", text)
            self.assertIn("refuses the", text)

    def test_catalogue_status_follows_the_origin(self):
        """No package installed from a .deb is called “managed by APT”."""
        profile = {"available": True, "origins_known": True, "dependencies": ["gimp-data"],
                   "kernels": ["linux-image-6.8.0-1-generic"], "mint_base": [],
                   "added": [{"name": "tool", "origin": "", "local_deb": True, "same_version_available": False},
                             {"name": "chrome", "origin": "https://dl.example stable/main", "local_deb": False,
                              "same_version_available": False},
                             {"name": "gimp", "origin": self.UBUNTU, "local_deb": False,
                              "same_version_available": True}],
                   "local_debs": [{"name": "tool"}]}
        names = ["tool", "chrome", "gimp", "gimp-data", "linux-image-6.8.0-1-generic", "bash", "firefox"]
        catalog = {"items": [{"installer_kind": "apt", "name": name, "status": "managed by APT / Update Manager",
                              "confidence": "high"} for name in names]
                   + [{"installer_kind": "flatpak", "name": "org.x", "status": "managed by Flatpak"}]}
        found = {item["name"]: item for item in apt_profile.annotate_catalog(catalog, profile)["items"]}
        self.assertTrue(found["tool"]["status"].startswith("installed from a .deb file"))
        self.assertEqual(found["tool"]["confidence"], "low")
        self.assertTrue(found["chrome"]["status"].startswith("installed version absent from the repository"))
        self.assertEqual(found["gimp"]["repository"], self.UBUNTU)
        self.assertIn("apt-added-dependencies.txt", found["gimp-data"]["status"])
        self.assertIn("do not install again", found["linux-image-6.8.0-1-generic"]["status"])
        self.assertEqual(found["org.x"]["status"], "managed by Flatpak")
        self.assertFalse([item for item in found.values() if item["status"] == "managed by APT / Update Manager"])

    def test_key_that_no_source_uses_is_pointed_out(self):
        """A key left in /etc/apt/keyrings with no signed-by naming it."""
        self.write("etc/apt/keyrings/earth.gpg", "k", self.root)
        self.write("etc/apt/keyrings/code.gpg", "k", self.root)
        self.write("etc/apt/sources.list", "deb http://archive.ubuntu.com/ubuntu noble main\n", self.root)
        self.write("etc/apt/sources.list.d/code.list",
                   "deb [signed-by=/etc/apt/keyrings/code.gpg] https://code.example stable main\n", self.root)
        self.write("etc/apt/sources.list.d/earth.list", "deb [arch=amd64] http://earth.example/deb stable main\n",
                   self.root)
        found = apt_profile.unreferenced_keys(apt_profile.read_sources(self.root), self.root)
        self.assertEqual(found, {"keys": ["earth.gpg"], "sources": ["/etc/apt/sources.list.d/earth.list"]})
        text = "\n".join(engine.added_software_markdown({"available": True, "unreferenced_keys": found}))
        self.assertIn("- Key: earth.gpg", text)
        self.assertIn("NO_PUBKEY", text)

    def test_passwords_in_urls_are_hidden_in_readable_lists(self):
        self.write("etc/apt/sources.list", f"deb https://me:{SECRET}@a.example stable main\n", self.root)
        found = apt_profile.read_sources(self.root)
        self.assertEqual(found[0]["uri"], "https://***@a.example")
        self.assertNotIn(SECRET, json.dumps(apt_profile.mask_value({"x": [f"https://u:{SECRET}@h/"]})))


class OtherProfileTests(Folder):
    def test_complete_dconf_dump_is_kept_whole(self):
        program = self.root / "dconf"
        program.write_text("#!/bin/sh\necho \"[$2]\"\necho \"key='value'\"\n")
        program.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{self.root}:/usr/bin:/bin"}):
            self.assertEqual(system_profile._dconf_complete(), "[/]\nkey='value'")
        prompt = restore_assistant.chatgpt_restore_prompt()
        self.assertIn(system_profile.DCONF_COMPLETE_FILE, prompt)

    def test_programs_installed_by_hand_are_in_the_catalogue(self):
        """A product folder, a compiled program and its service; scripts and links are not products."""
        prefix, units = self.root / "local", self.root / "units"
        self.write("Publisher/Product/14.3/bin/p", base=prefix)
        self.write("bin/tool", b"\x7fELF" + b"0" * 60, prefix)
        self.write("bin/script", "#!/bin/sh\n", prefix)
        (prefix / "bin/link").symlink_to("tool")
        self.write("tool.service", f"[Service]\nExecStart={prefix}/bin/tool serve\n", units)
        found = {item["name"]: item for item in software_discovery._local_prefix_programs(prefix, units)}
        self.assertEqual(set(found), {"Product", "tool"})
        self.assertEqual(found["Product"]["current_version"], "14.3")
        self.assertEqual(found["tool"]["services"], ["tool.service"])

    def test_flatpak_remotes_keep_their_address(self):
        report = {"packages": {"flatpak_remotes": ["flathub\thttps://dl.flathub.org/repo/\tsystem"]}}
        text = restore_catalog.catalog_markdown(restore_catalog.build_restore_catalog(report))
        self.assertIn("https://dl.flathub.org/repo/", text)


class PromptTests(unittest.TestCase):
    def test_prompt_names_the_files_the_package_really_contains(self):
        prompt = restore_assistant.chatgpt_restore_prompt()
        for name in ("apt-added.txt", "apt-manual.txt", "NOT-INCLUDED.md", "system-config/INDEX.json", "netplan",
                     "fstab", "crontab", "udev", "i386", "flatpak-remotes.txt", "autostart", "--numeric-owner"):
            self.assertIn(name, prompt)
        self.assertNotIn("__VERSION__", prompt)

    def test_metadata_writes_every_package_list_named_by_the_prompt(self):
        source = Path(engine.__file__).read_text(encoding="utf-8")
        named = set(re.findall(r"migration/packages/([a-z0-9-]+\.(?:txt|json))", restore_assistant.chatgpt_restore_prompt()))
        self.assertTrue(named)
        for name in named:
            self.assertIn(f'"{name}"', source, name)


if __name__ == "__main__":
    unittest.main()
