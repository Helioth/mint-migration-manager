import json
import unittest

import restore_catalog


class RestoreCatalogTests(unittest.TestCase):
    def test_catalog_maps_archive_roots_and_source_system(self):
        report = {
            "source_home": "/home/source-user",
            "system": {
                "distribution": "Linux Mint",
                "version": "22.3",
                "kernel": "6.14.0",
                "architecture": "x86_64",
                "hostname": "source-host",
                "wine_version": ["wine-9.0"],
            },
            "backup_plan": {
                "files": 17,
                "bytes": 4096,
                "home_archive_path": "home/source-user",
                "archive_roots": [{
                    "source_path": "/home/source-user",
                    "archive_path": "home/source-user",
                    "category": "home_files",
                    "files": 17,
                    "bytes": 4096,
                    "unreadable": 0,
                }],
            },
            "packages": {
                "dpkg": [
                    {"name": "git", "version": "1:2.43", "installed_size_bytes": 900000},
                    {"name": "curl", "version": "8.5", "installed_size_bytes": 700000},
                ],
                "apt_manual": ["git", "curl"],
                "flatpak": ["org.example.App\t1.2.3\tstable\tx86_64\tflathub\tuser\tapp/org.example.App/x86_64/stable"],
                "snap": ["core22"],
                "pipx": {"aider-chat": {}},
                "pip_global": ["Pillow==10.0"],
                "npm_global": ["typescript@5"],
                "cargo": ["ripgrep"],
                "vscode": ["ms-python.python@2024"],
                "ollama": ["gemma3:4b"],
            },
            "docker": {"available": False},
            "virtual_machines": {"available": False},
            "configuration_locations": [],
            "system_reference_files": [],
            "coverage": {"browser_profiles_included": True},
            "warnings": [],
        }
        catalog = restore_catalog.build_restore_catalog(report)
        self.assertEqual(catalog["catalog_level"], "full")
        self.assertEqual(catalog["source"]["home_path"], "/home/source-user")
        self.assertEqual(catalog["source"]["wine_version"], ["wine-9.0"])
        self.assertEqual(catalog["archive"]["roots"][0]["archive_path"], "home/source-user")
        self.assertNotIn("excluded_component_names", catalog["archive"])
        self.assertIn("NOT-INCLUDED.md", catalog["archive"]["exclusion_note"])
        self.assertIn("NOT-INCLUDED.md", catalog["package_files"]["not_included"])
        self.assertEqual(catalog["packages"]["flatpak"][0]["origin"], "flathub")
        self.assertEqual(catalog["packages"]["flatpak"][0]["version"], "1.2.3")
        self.assertEqual(catalog["packages"]["flatpak"][0]["branch"], "stable")
        self.assertEqual(catalog["packages"]["apt_manual"], ["git", "curl"])
        self.assertEqual(catalog["packages"]["apt_manual_details"][0]["version"], "1:2.43")
        self.assertEqual(len(catalog["packages"]["dpkg_installed"]), 2)
        markdown = restore_catalog.catalog_markdown(catalog)
        self.assertIn("What is not in the package", markdown)
        self.assertIn("NOT-INCLUDED.md", markdown)
        self.assertNotIn("at any depth", markdown)
        self.assertIn("Archived roots and their places", markdown)
        self.assertIn("home/source-user", markdown)
        self.assertIn("Flatpak applications", markdown)

    def test_catalog_preserves_scout_evidence_and_global_python_reference_policy(self):
        report={
            "source_home":"/home/source-user","system":{},
            "backup_plan":{"archive_roots":[]},"packages":{},"docker":{},
            "virtual_machines":{},
            "software_catalog":{
                "schema_version":2,
                "items":[{
                    "name":"Demo","installer_kind":"local","source":"GitHub",
                    "current_version":"1.0","target_path":"/home/source-user/demo",
                    "repository":"owner/demo","repository_evidence":"git remote origin",
                    "official_website":"","latest_version":"1.1","latest_release_date":"",
                    "latest_release_url":"https://github.com/owner/demo/releases",
                    "download_assets":[],"status":"manual update to be reviewed",
                    "reinstall_recommendation":"Check the publisher.",
                    "local_copy_required":False,"confidence":"high",
                    "update_scout":{"installed_version":"1.0","available_version":"1.1",
                                    "fresh":True,"item_ids":["manual:desktop:demo.desktop"]},
                }],
                "python_global_reference":[{
                    "name":"Pillow","version":"10.0",
                    "provenance":"not established by pip freeze",
                    "reinstall_policy":"do not install again as a whole",
                }],
                "python_global_policy":"For diagnosis only.",
                "mint_update_scout":{"available":True,"read_only":True,
                                     "records_count":2,"matched_items":1,
                                     "records":[],"policy":"Evidence only."},
            },
        }
        catalog=restore_catalog.build_restore_catalog(report)
        software=catalog["software"]
        self.assertEqual(catalog["schema_version"],3)
        self.assertEqual(software["items"][0]["update_scout"]["available_version"],"1.1")
        self.assertEqual(software["python_global_reference"][0]["name"],"Pillow")
        self.assertTrue(software["mint_update_scout"]["read_only"])
        markdown=restore_catalog.catalog_markdown(catalog)
        self.assertIn("Global Python references",markdown)
        self.assertIn("Corroboration from Update Scout",markdown)
        self.assertIn("Scout (installed / available)",markdown)
        self.assertIn("do not install again as a whole",markdown)

    def test_catalog_exposes_all_vm_reproducibility_dependencies(self):
        report={
            "source_home":"/home/source-user","system":{},"backup_plan":{"archive_roots":[]},
            "packages":{},"docker":{},
            "virtual_machines":{
                "available":True,"guests":["win11"],"pools":["default"],
                "disk_files":[{"guest":"win11","path":"/var/lib/libvirt/images/win11.qcow2"}],
                "firmware_files":[{"guest":"win11","path":"/var/lib/libvirt/qemu/nvram/win11_VARS.fd",
                                   "kind":"uefi-nvram","template":"/usr/share/OVMF/OVMF_VARS_4M.fd"}],
                "tpm_state_dirs":[{"guest":"win11","uuid":"domain-uuid",
                                   "path":"/var/lib/libvirt/swtpm/domain-uuid",
                                   "backend":"emulator","version":"2.0"}],
                "backing_files":[{"guest":"win11","path":"/var/lib/libvirt/images/base.qcow2"}],
                "backing_chain_checks":[{"guest":"win11","disk_path":"/var/lib/libvirt/images/win11.qcow2",
                                         "verified":False,"status":"permission-or-read-error",
                                         "backing_files":[],"method":"qemu-img info --backing-chain"}],
            },
        }
        catalog=restore_catalog.build_restore_catalog(report)
        vm=catalog["virtual_machines"]
        self.assertEqual(vm["firmware_files"][0]["kind"],"uefi-nvram")
        self.assertEqual(vm["tpm_state_dirs"][0]["uuid"],"domain-uuid")
        self.assertEqual(vm["backing_files"][0]["path"],"/var/lib/libvirt/images/base.qcow2")
        self.assertFalse(vm["backing_chain_checks"][0]["verified"])
        markdown=restore_catalog.catalog_markdown(catalog)
        self.assertIn("NVRAM files",markdown)
        self.assertIn("TPM states",markdown)

    def test_catalog_marks_root_measurements_incomplete_when_unreadable(self):
        report={"source_home":"/home/source-user","system":{},
                "backup_plan":{"archive_roots":[{"source_path":"/var/lib/libvirt/images",
                    "archive_path":"var/lib/libvirt/images","category":"virtual_machines",
                    "files":0,"bytes":0,"unreadable":1}]},
                "packages":{},"docker":{},"virtual_machines":{}}
        catalog=restore_catalog.build_restore_catalog(report)
        row=catalog["data_roots"][0]
        self.assertEqual(row["files"],0)
        self.assertEqual(row["unreadable"],1)
        self.assertFalse(row["measurement_complete"])

    def test_catalog_never_exports_docker_environment_or_command_secrets(self):
        report = {
            "source_home": "/home/source-user",
            "system": {},
            "backup_plan": {"archive_roots": []},
            "packages": {},
            "docker": {
                "available": True,
                "images": ["registry.example/app:latest\t1.2GB\tsha256:abc"],
                "container_inspect": [{
                    "Name": "/web",
                    "Config": {
                        "Image": "registry.example/app:latest",
                        "Env": ["DATABASE_PASSWORD=SUPER_SECRET_VALUE"],
                        "Cmd": ["--token", "SUPER_SECRET_CMD_VALUE"],
                        "Entrypoint": ["/entrypoint"],
                    },
                    "State": {"Status": "running"},
                    "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
                    "Mounts": [{
                        "Type": "volume", "Name": "web-data",
                        "Source": "/var/lib/docker/volumes/web-data/_data",
                        "Destination": "/var/lib/app", "RW": True,
                    }],
                }],
                "volume_inspect": [{
                    "Name": "web-data", "Driver": "local",
                    "Mountpoint": "/var/lib/docker/volumes/web-data/_data",
                    "Labels": {"secret": "VOLUME_LABEL_SECRET"},
                }],
            },
            "virtual_machines": {},
        }
        catalog = restore_catalog.build_restore_catalog(report)
        serialized = json.dumps(catalog, ensure_ascii=False)
        for secret in ("SUPER_SECRET_VALUE", "SUPER_SECRET_CMD_VALUE", "VOLUME_LABEL_SECRET"):
            self.assertNotIn(secret, serialized)
        self.assertNotIn("Config.Env", serialized)
        self.assertNotIn("Entrypoint", serialized)
        self.assertEqual(catalog["docker"]["containers"][0]["image"], "registry.example/app:latest")
        self.assertEqual(catalog["docker"]["containers"][0]["restart_policy"], "unless-stopped")
        self.assertEqual(catalog["docker"]["containers"][0]["mounts"][0]["name"], "web-data")
        self.assertTrue(catalog["privacy"]["docker_environment_values_included"])
        self.assertTrue(catalog["privacy"]["raw_container_inspect_included"])
        self.assertTrue(catalog["privacy"]["reproducibility_over_confidentiality"])

    def test_catalog_markdown_does_not_claim_optional_roots_are_off_by_default(self):
        report={"source_home":"/home/source-user","system":{},
                "backup_plan":{"archive_roots":[]},
                "packages":{},"docker":{},"virtual_machines":{},
                "migration_options":{"docker_images":True,"vm_disks":True,"waydroid_data":True,
                                     "include_downloads":True}}
        markdown=restore_catalog.catalog_markdown(restore_catalog.build_restore_catalog(report))
        self.assertIn("the state really selected",markdown)
        self.assertNotIn("disabled by default",markdown)

    def test_legacy_catalog_is_honest_about_missing_root_map(self):
        catalog = restore_catalog.build_legacy_restore_catalog({
            "source_size": 4096,
            "source_files": 10,
            "archive_size": 2048,
            "sha256": "a" * 64,
            "encrypted": False,
        }, "mint-migration.tar.zst")
        self.assertEqual(catalog["catalog_level"], "summary-only")
        self.assertEqual(catalog["archive"]["roots"], [])
        self.assertIn("do not assume", " ".join(catalog["warnings"]).lower())
        markdown = restore_catalog.legacy_catalog_markdown(catalog)
        self.assertIn("not have the detailed catalogue", markdown)
        self.assertIn("Config.Env", markdown)


if __name__ == "__main__":
    unittest.main()
