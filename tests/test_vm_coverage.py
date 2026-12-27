import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine


class VirtualMachineCoverageTests(unittest.TestCase):
    def test_vm_inventory_collects_guest_and_pool_xml_and_disk_paths(self):
        guest_xml = """<domain>
          <name>qa-vm</name><uuid>11111111-2222-3333-4444-555555555555</uuid>
          <os><nvram template='/usr/share/OVMF/OVMF_VARS.fd'>/tmp/qa-vm_VARS.fd</nvram></os>
          <devices>
            <disk type='file'><source file='/tmp/qa-vm.qcow2'/><target dev='vda'/>
              <backingStore><format type='qcow2'/><source file='/tmp/qa-vm-base.qcow2'/></backingStore>
            </disk>
            <disk type='block'><source dev='/dev/loop0'/></disk>
            <tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>
          </devices></domain>"""
        pool_xml = "<pool type='dir'><name>qa-pool</name></pool>"

        def fake_command(args, timeout=60, binary=False):
            if args[:3] == ["virsh", "list", "--all"]:
                return 0, "qa-vm\n", ""
            if args[:3] == ["virsh", "pool-list", "--all"]:
                return 0, "qa-pool\n", ""
            if args[1:2] == ["domblklist"]:
                return 0, "Type Device Target Source", ""
            if args[1:2] == ["dumpxml"]:
                return 0, guest_xml, ""
            if args[1:2] == ["pool-dumpxml"]:
                return 0, pool_xml, ""
            if args[1:2] == ["domblkinfo"]:
                return 0, "Capacity: 10737418240" + chr(10) + "Allocation: 2097152" + chr(10) + "Physical: 3145728" + chr(10), ""
            if args[1:2] == ["info"]:
                return 0, json.dumps([
                    {"filename":"/tmp/qa-vm.qcow2","format":"qcow2",
                     "backing-filename":"/tmp/qa-vm-base.qcow2"},
                    {"filename":"/tmp/qa-vm-base.qcow2","format":"qcow2"},
                ]), ""
            return 1, "", "unhandled"

        with patch.object(engine.shutil, "which", return_value="/usr/bin/virsh"), \
             patch.object(engine, "command", side_effect=fake_command):
            result = engine.vm_inventory()
        self.assertEqual(result["domain_xml"][0]["name"], "qa-vm")
        self.assertIn("qa-vm.qcow2", result["domain_xml"][0]["xml"])
        self.assertEqual(result["pool_xml"][0]["name"], "qa-pool")
        self.assertTrue(result["backing_chain_checks"][0]["verified"])
        self.assertEqual(result["backing_chain_checks"][0]["backing_files"],
                         ["/tmp/qa-vm-base.qcow2"])
        self.assertEqual(len(result["backing_files"]),1,result["backing_files"])
        self.assertEqual(result["backing_files"][0]["detected_by"],"domain-xml+qemu-img")
        self.assertEqual(result["disk_files"], [{
            "guest":"qa-vm","path":"/tmp/qa-vm.qcow2","target":"vda",
            "allocated_bytes":2097152,"capacity_bytes":10737418240,"physical_bytes":3145728,
        }])
        self.assertEqual(result["firmware_files"], [{
            "guest": "qa-vm", "path": "/tmp/qa-vm_VARS.fd",
            "kind": "uefi-nvram", "template": "/usr/share/OVMF/OVMF_VARS.fd",
        }])
        self.assertEqual(result["tpm_state_dirs"], [{
            "guest": "qa-vm",
            "uuid": "11111111-2222-3333-4444-555555555555",
            "path": "/var/lib/libvirt/swtpm/11111111-2222-3333-4444-555555555555",
            "backend": "emulator", "version": "2.0",
        }])
        self.assertEqual(result["backing_files"], [{
            "guest": "qa-vm", "path": "/tmp/qa-vm-base.qcow2",
            "source_disk":"/tmp/qa-vm.qcow2","detected_by":"domain-xml+qemu-img",
        }])

    def test_vm_backup_roots_keep_xml_paths_when_user_cannot_stat_them(self):
        with tempfile.TemporaryDirectory(prefix="mm-vm-inaccessible-roots-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            protected=Path(temp)/"root-only"
            vm={
                "disk_files":[{"guest":"qa-vm","path":str(protected/"disk.qcow2"),
                               "allocated_bytes":7*1024**3}],
                "firmware_files":[{"guest":"qa-vm","path":str(protected/"vars.fd")}],
                "tpm_state_dirs":[{"guest":"qa-vm","path":str(protected/"swtpm")}],
                "backing_files":[{"guest":"qa-vm","path":str(protected/"base.qcow2")}],
            }
            original_stat=Path.stat
            def denied_stat(path,*args,**kwargs):
                if path==protected or protected in path.parents:
                    raise PermissionError("root-only test fixture")
                return original_stat(path,*args,**kwargs)
            with patch.object(engine,"HOME",home):
                with patch.object(Path,"stat",new=denied_stat):
                    roots=engine.backup_roots({
                        "personal_data":False,"theme_assets":False,"include_downloads":False,
                        "local_applications":False,"docker_images":False,"vm_disks":True,
                        "waydroid_data":False,
                    },vm_meta=vm)
            rootset={Path(x) for x in roots}
            self.assertTrue({Path(x["path"]) for group in vm.values() if isinstance(group,list)
                             for x in group if isinstance(x,dict) and x.get("path")}.issubset(rootset))

    def test_vm_inventory_keeps_inaccessible_dependencies_in_manifest_but_marks_unreadable(self):
        with tempfile.TemporaryDirectory(prefix="mm-vm-inaccessible-inventory-") as temp:
            protected=Path(temp)/"root-only"
            vm={
                "disk_files":[{"guest":"qa-vm","path":str(protected/"disk.qcow2"),
                               "allocated_bytes":7*1024**3}],
                "firmware_files":[{"guest":"qa-vm","path":str(protected/"vars.fd")}],
                "tpm_state_dirs":[{"guest":"qa-vm","path":str(protected/"swtpm")}],
                "backing_files":[{"guest":"qa-vm","path":str(protected/"base.qcow2")}],
            }
            report={"virtual_machines":vm,"docker":{},"software_catalog":{},"system_profile":{},
                    "summary":{}}
            original_stat=Path.stat
            original_lstat=os.lstat
            home=Path(temp)/"home"
            home.mkdir()
            def denied_lstat(path,*args,**kwargs):
                if str(path).startswith((str(protected),"/var/lib/libvirt/images")):
                    raise PermissionError("root-only test fixture")
                return original_lstat(path,*args,**kwargs)
            def denied_stat(path,*args,**kwargs):
                if (path==protected or protected in path.parents
                        or path==Path("/var/lib/libvirt/images")):
                    raise PermissionError("root-only test fixture")
                return original_stat(path,*args,**kwargs)
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"command",return_value=(0,"","")):
                    with patch.object(Path,"stat",new=denied_stat):
                        with patch.object(Path,"lstat",new=denied_stat), \
                                patch.object(engine.os,"lstat",new=denied_lstat):
                            cache=engine.build_migration_inventory(report)
            expected={str(Path(item["path"]).resolve(strict=False))
                      for group in ("disk_files","firmware_files","tpm_state_dirs","backing_files")
                      for item in vm[group]}
            self.assertTrue(expected.issubset(set(cache["root_groups"]["vm_disks"])))
            self.assertEqual(cache["unreadable"]["vm_disks"],5)     # the four files and the image folder
            self.assertEqual(cache["extra_bytes"]["vm_disks"],7*1024**3)
            self.assertEqual(cache["extra_files"]["vm_disks"],1)

    def test_missing_declared_vm_dependency_is_preserved_but_not_counted_as_unreadable(self):
        with tempfile.TemporaryDirectory(prefix="mm-vm-missing-dependency-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            missing=Path(temp)/"missing.qcow2"
            vm={
                "disk_files":[{"guest":"qa-vm","path":str(missing)}],
                "firmware_files":[],"tpm_state_dirs":[],"backing_files":[],
            }
            report={"virtual_machines":vm,"docker":{},"software_catalog":{},
                    "system_profile":{},"summary":{}}
            original_lstat=Path.lstat
            def missing_image_directory(path):
                if path==Path("/var/lib/libvirt/images"):
                    raise FileNotFoundError(str(path))
                return original_lstat(path)
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"command",return_value=(1,"","")):
                    with patch.object(Path,"lstat",new=missing_image_directory):
                        cache=engine.build_migration_inventory(report)
            self.assertIn(str(missing),cache["root_groups"]["vm_disks"])
            self.assertEqual(cache["unreadable"]["vm_disks"],0)
            self.assertEqual(cache["extra_bytes"]["vm_disks"],0)

    def test_vm_backup_roots_include_nvram_tpm_and_backing_dependencies(self):
        with tempfile.TemporaryDirectory(prefix="mm-vm-dependency-roots-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            nvram=Path(temp)/"nvram.fd"
            nvram.write_bytes(b"nvram")
            tpm=Path(temp)/"swtpm"
            tpm.mkdir()
            (tpm/"tpm2-00.permall").write_bytes(b"state")
            backing=Path(temp)/"base.qcow2"
            backing.write_bytes(b"base")
            disk=Path(temp)/"guest.qcow2"
            disk.write_bytes(b"disk")
            vm={
                "disk_files":[{"guest":"qa-vm","path":str(disk)}],
                "firmware_files":[{"guest":"qa-vm","path":str(nvram)}],
                "tpm_state_dirs":[{"guest":"qa-vm","path":str(tpm)}],
                "backing_files":[{"guest":"qa-vm","path":str(backing)}],
            }
            with patch.object(engine,"HOME",home):
                roots=engine.backup_roots({
                    "personal_data":False,"theme_assets":False,"include_downloads":False,
                    "local_applications":False,"docker_images":False,"vm_disks":True,
                    "waydroid_data":False,
                },vm_meta=vm)
            resolved={Path(x).resolve() for x in roots}
            self.assertTrue({disk.resolve(),nvram.resolve(),tpm.resolve(),backing.resolve()}.issubset(resolved))

    def test_vm_inventory_does_not_assume_empty_backing_chain_when_qemu_img_is_denied(self):
        guest_xml="""<domain><name>qa-vm</name><uuid>11111111-2222-3333-4444-555555555555</uuid>
        <devices><disk type='file'><source file='/root-only/qa-vm.qcow2'/>
        <target dev='vda'/></disk></devices></domain>"""
        def fake_command(args,timeout=60,binary=False):
            if args[:3]==["virsh","list","--all"]:
                return 0,"qa-vm\n",""
            if args[:3]==["virsh","pool-list","--all"]:
                return 0,"",""
            if args[1:2]==["domblklist"]:
                return 0,"Type Device Target Source",""
            if args[1:2]==["dumpxml"]:
                return 0,guest_xml,""
            if args[1:2]==["domblkinfo"]:
                return 0,"Capacity: 85899345920\nAllocation: 1073741824\nPhysical: 1073741824\n",""
            if args[1:2]==["info"]:
                return 1,"","Could not open image: Permission denied"
            return 1,"","unhandled"
        with patch.object(engine.shutil,"which",return_value="/usr/bin/tool"):
            with patch.object(engine,"command",side_effect=fake_command):
                with patch.object(Path,"is_file",return_value=True):
                    result=engine.vm_inventory()
        self.assertEqual(len(result["backing_chain_checks"]),1)
        check=result["backing_chain_checks"][0]
        self.assertFalse(check["verified"])
        self.assertEqual(check["status"],"permission-or-read-error")
        self.assertEqual(result["backing_files"],[])
        self.assertTrue(any("Backing chain" in item for item in result["warnings"]))

    def test_vm_disk_archive_requires_guest_to_be_shutdown_and_stable(self):
        vm = {"disk_files": [
            {"guest": "qa-vm", "path": "/var/lib/libvirt/images/qa-vm.qcow2"},
            {"guest": "qa-vm", "path": "/var/lib/libvirt/images/qa-vm-data.qcow2"},
        ]}
        with patch.object(engine, "command", return_value=(0, "shut off\n", "")) as cmd:
            before = engine.verify_vm_disks_quiescent(vm)
            after = engine.verify_vm_archive_state_unchanged(vm, before)
        self.assertEqual(before, {"qa-vm": "shut off"})
        self.assertEqual(after, before)
        self.assertEqual(cmd.call_count, 2)

    def test_vm_firmware_and_tpm_state_also_require_quiescent_guest(self):
        vm = {
            "disk_files": [],
            "firmware_files": [{"guest": "qa-vm", "path": "/tmp/vars.fd"}],
            "tpm_state_dirs": [{"guest": "qa-vm", "path": "/tmp/swtpm"}],
            "backing_files": [],
        }
        with patch.object(engine, "command", return_value=(0, "shut off\n", "")) as cmd:
            states = engine.verify_vm_disks_quiescent(vm)
        self.assertEqual(states, {"qa-vm": "shut off"})
        self.assertEqual(cmd.call_count, 1)
        with patch.object(engine, "command", return_value=(0, "running\n", "")):
            with self.assertRaisesRegex(RuntimeError, "is in the state"):
                engine.verify_vm_disks_quiescent(vm)

    def test_vm_disk_archive_refuses_running_paused_or_unknown_guest(self):
        vm = {"disk_files": [{"guest": "qa-vm", "path": "/tmp/qa-vm.qcow2"}]}
        for state in ("running", "paused", "shut down", ""):
            with self.subTest(state=state), patch.object(engine, "command", return_value=(0, state, "")):
                with self.assertRaisesRegex(RuntimeError, "VM|state"):
                    engine.verify_vm_disks_quiescent(vm)
        with patch.object(engine, "command", return_value=(1, "", "permission denied")):
            with self.assertRaisesRegex(RuntimeError, "cannot be checked"):
                engine.verify_vm_disks_quiescent(vm)

    def test_vm_state_change_during_archive_is_detected(self):
        vm = {"disk_files": [{"guest": "qa-vm", "path": "/tmp/qa-vm.qcow2"}]}
        with patch.object(engine, "command", return_value=(0, "running", "")):
            with self.assertRaisesRegex(RuntimeError, "is in the state"):
                engine.verify_vm_archive_state_unchanged(vm, {"qa-vm": "shut off"})

    def test_vm_disk_nvram_and_tpm_roots_share_virtual_machine_category(self):
        for path in (
            "/var/lib/libvirt/images/win11.qcow2",
            "/var/lib/libvirt/qemu/nvram/win11_VARS.fd",
            "/var/lib/libvirt/swtpm/domain-uuid",
        ):
            self.assertEqual(engine.classify_backup_root(path),"virtual_machines",path)

    def test_vm_definitions_and_disk_map_are_embedded_in_package(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-vm-manifest-") as temp:
            stage = Path(temp) / "stage"
            report = {
                "packages": {
                    "apt_manual": [], "flatpak": [], "vscode": [], "ollama": [],
                    "snap": [], "pipx": {}, "pip_global": [], "npm_global": [], "cargo": []
                },
                "summary": {}, "coverage": {}, "system_reference_files": [],
                "migration_options":{"vm_disks":True},
                "virtual_machines": {
                    "available": True, "guests": ["qa-vm"], "pools": ["qa-pool"],
                    "storage": [], "warnings": [],
                    "domain_xml": [{"name": "qa-vm", "xml": "<domain><name>qa-vm</name></domain>"}],
                    "pool_xml": [{"name": "qa-pool", "xml": "<pool><name>qa-pool</name></pool>"}],
                    "disk_files": [{"guest": "qa-vm", "path": "/var/lib/libvirt/images/qa-vm.qcow2"}],
                    "firmware_files": [{"guest":"qa-vm","path":"/var/lib/libvirt/qemu/nvram/qa-vm_VARS.fd",
                                        "kind":"uefi-nvram","template":"/usr/share/OVMF/OVMF_VARS.fd"}],
                    "tpm_state_dirs": [{"guest":"qa-vm","uuid":"qa-uuid",
                                       "path":"/var/lib/libvirt/swtpm/qa-uuid",
                                       "backend":"emulator","version":"2.0"}],
                    "backing_files": [{"guest":"qa-vm","path":"/var/lib/libvirt/images/base.qcow2"}],
                    "backing_chain_checks": [{"guest":"qa-vm","disk_path":"/var/lib/libvirt/images/qa-vm.qcow2",
                                              "verified":False,"status":"permission-or-read-error",
                                              "backing_files":[],"method":"qemu-img info --backing-chain"}]
                }
            }
            engine.write_metadata(stage, report)
            vmroot = stage / "migration" / "virtual-machines"
            self.assertTrue(list((vmroot / "domains").glob("*.xml")))
            self.assertTrue(list((vmroot / "pools").glob("*.xml")))
            disks = json.loads((vmroot / "disk-files.json").read_text())
            self.assertEqual(disks[0]["path"], "/var/lib/libvirt/images/qa-vm.qcow2")
            self.assertEqual(json.loads((vmroot/"firmware-files.json").read_text())[0]["kind"],"uefi-nvram")
            self.assertEqual(json.loads((vmroot/"tpm-state-dirs.json").read_text())[0]["uuid"],"qa-uuid")
            self.assertEqual(json.loads((vmroot/"backing-files.json").read_text())[0]["path"],
                             "/var/lib/libvirt/images/base.qcow2")
            check=json.loads((vmroot/"backing-chain-checks.json").read_text())[0]
            self.assertFalse(check["verified"])
            self.assertEqual(check["status"],"permission-or-read-error")
            prompt = engine.restore_assistant.chatgpt_restore_prompt()
            for name in ("disk-files.json", "firmware-files.json", "tpm-state-dirs.json",
                         "backing-files.json", "backing-chain-checks.json"):
                self.assertIn(name, prompt)
            self.assertIn("virsh define", prompt)

if __name__ == "__main__":
    unittest.main()
