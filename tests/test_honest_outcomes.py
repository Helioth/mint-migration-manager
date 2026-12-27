"""A creation or an analysis never says “success” when something essential failed."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine
import package_factory as factory
import privileged_archive
import system_profile


class Folder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mmm-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source, self.destination = self.root / "Documents", self.root / "usb"
        self.source.mkdir()
        self.destination.mkdir()
        (self.source / "letter.txt").write_text("hello")

    def program(self, name, text):
        folder = self.root / "bin"
        folder.mkdir(exist_ok=True)
        (folder / name).write_text("#!/bin/sh\n" + text)
        (folder / name).chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{folder}:/usr/bin:/bin"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def packages(self):
        return sorted(self.destination.iterdir())

    def info(self, result, name):
        return (Path(result["directory"]) / "RESTORE-INFO" / name).read_text(encoding="utf-8")


class UnansweredQuestionTests(Folder):
    """“0 programs” and “the tool did not answer” are two different things."""

    def test_a_failing_tool_is_recorded_and_an_absent_one_is_not(self):
        self.program("flatpak", "echo 'error: Unable to open the installation' >&2; exit 1\n")
        failures = []
        self.assertEqual(engine.query(failures, "Flatpak applications", ["flatpak", "list"]), [])
        self.assertEqual(engine.query(failures, "other", ["tool-that-does-not-exist"]), [])
        self.assertEqual(failures, [{"what": "Flatpak applications", "tool": "flatpak",
                                     "error": "error: Unable to open the installation"}])

    def test_a_tool_that_hangs_is_recorded(self):
        self.program("snap", "exec sleep 20\n")
        failures = []
        self.assertEqual(engine.query(failures, "Snap packages", ["snap", "list"], 0.3), [])
        self.assertIn("no answer", failures[0]["error"])

    def test_the_npm_list_is_kept_when_npm_complains_about_a_detail(self):
        self.program("npm", "echo /usr/lib; echo '+-- typescript@5.9.2'; echo 'npm error extraneous' >&2; exit 1\n")
        failures = []
        rows = engine.query(failures, "npm", ["npm", "list", "-g"],
                            usable=lambda found: any("-- " in row for row in found))
        self.assertIn("+-- typescript@5.9.2", rows)
        self.assertEqual(failures, [])

    def test_one_byte_that_is_not_utf8_does_not_empty_a_list(self):
        self.program("flatpak", "printf 'org.gimp.GIMP\\nCaf\\351\\n'\n")
        self.assertEqual(engine.lines(["flatpak", "list"]), ["org.gimp.GIMP", "Caf\ufffd"])

    def test_passwords_of_an_address_are_hidden_in_the_recorded_error(self):
        failures = []
        engine.note_failure(failures, "pip", "pip", "no answer from https://me:p@ss@repo.example/simple")
        self.assertEqual(failures[0]["error"], "no answer from https://***@repo.example/simple")

    def test_docker_that_does_not_answer_is_a_failure_not_an_empty_docker(self):
        with mock.patch.object(engine.shutil, "which", return_value="/usr/bin/docker"), \
                mock.patch.object(engine, "command", return_value=(1, "", "permission denied")):
            found = engine.docker_inventory()
        self.assertEqual(found["failures"], [{
            "what": "Docker containers, Docker images, Docker volumes, Docker networks", "tool": "docker",
            "error": "permission denied"}])

    def test_a_container_that_cannot_be_inspected_is_named(self):
        def run(args, timeout=60, binary=False):
            if args[:2] == ["docker", "ps"]:
                return 0, "base\tpostgres\tUp\n", ""
            return (0, "not json", "") if args[:2] == ["docker", "inspect"] else (0, "", "")

        with mock.patch.object(engine.shutil, "which", return_value="/usr/bin/docker"), \
                mock.patch.object(engine, "command", side_effect=run):
            found = engine.docker_inventory()
        self.assertEqual([item["what"] for item in found["failures"]], ["Docker container base"])

    def test_a_settings_dump_is_whole_or_absent_and_said(self):
        self.program("dconf", "case $2 in /) head -c 300 /dev/zero | tr '\\0' a;; /org/nemo/) exit 3;; *) echo '[a]';; esac\n")
        problems = []
        with mock.patch.object(system_profile, "MAX_DUMP", 100):
            exports = system_profile._dconf_exports(problems)
            complete = system_profile._dconf_complete(problems)
        self.assertNotIn("/org/nemo/", exports)
        self.assertEqual((exports["/org/cinnamon/"], complete), ("[a]", ""))
        self.assertEqual([item["error"] for item in problems],
                         ["code 3", "export too large, left out rather than cut"])

    def test_the_package_lists_the_unanswered_questions(self):
        failure = {"what": "Flatpak applications", "tool": "flatpak", "error": "code 1"}
        result = factory.create([self.source], self.destination, failures=[failure])
        self.assertEqual(result["inventory_failures"], [failure])
        self.assertIn("## Incomplete inventory", self.info(result, "NOT-INCLUDED.md"))
        catalog = json.loads(self.info(result, "RESTORE-CATALOG.json"))
        self.assertEqual(catalog["inventory_failures"], [failure])
        self.assertIn("Flatpak applications (flatpak): code 1", self.info(result, "RESTORE-CATALOG.md"))


class EssentialFailureTests(Folder):
    def judge(self, warnings, options=None, **report):
        plan = report.pop("plan", {"paths": [str(self.source)], "by_root": []})
        return engine.essential_failures(warnings, report, plan, {"vm_disks": True, "docker_images": True,
                                                                  **(options or {})})

    def test_harmless_remarks_are_not_failures(self):
        path = str(self.source / "x")
        self.assertEqual(self.judge([
            {"path": path, "kind": "special", "error": "socket"}, {"path": path, "kind": "link", "error": "lien"},
            {"path": path, "kind": "absent", "cause": "vanished", "error": "vanished"},
            {"path": path, "kind": "changed", "error": "changed"},
            {"path": path, "kind": "incomplete", "cause": "shortened", "error": "shortened"}]), [])

    def test_the_parts_of_a_virtual_machine_are_named(self):
        vm = {"disk_files": [{"guest": "win11", "path": "/images/win11.qcow2"}],
              "firmware_files": [{"guest": "win11", "path": "/nvram/win11.fd"}],
              "tpm_state_dirs": [{"guest": "win11", "path": "/swtpm/uuid"}],
              "backing_files": [{"guest": "win11", "path": "/images/base.qcow2"}],
              "uncopied_disks": [{"guest": "nas", "target": "vdb", "type": "block", "source": "/dev/sdb1"}]}
        found = self.judge([
            {"path": "/images/win11.qcow2", "kind": "changed", "error": "e"},
            {"path": "/nvram/win11.fd", "kind": "absent", "cause": "vanished", "error": "e"},
            {"path": "/swtpm/uuid/tpm2-00.permall", "kind": "absent", "cause": "denied", "error": "e"},
            {"path": "/images/base.qcow2", "kind": "incomplete", "cause": "io", "error": "e"}], virtual_machines=vm)
        self.assertEqual([item["what"] for item in found],
                         ["disk of the VM win11", "UEFI NVRAM of the VM win11", "TPM state of the VM win11",
                          "base disk of the VM win11", "disk of the VM nas"])
        # Not chosen: nothing is missing.
        self.assertEqual(self.judge([], {"vm_disks": False}, virtual_machines=vm), [])

    def test_docker_volumes_and_binds(self):
        docker = {"volume_inspect": [{"Name": "pg", "Mountpoint": "/docker/pg/_data"}],
                  "container_inspect": [{"Name": "/web", "Mounts": [{"Type": "bind", "Source": "/srv/web"}]}]}
        found = self.judge([
            {"path": "/docker/pg/_data/base/1", "kind": "changed", "error": "e"},
            {"path": "/srv/web/page.tmp", "kind": "absent", "cause": "vanished", "error": "e"},
            {"path": "/srv/web", "kind": "absent", "cause": "vanished", "error": "e"}], docker=docker)
        self.assertEqual([(item["what"], item["path"]) for item in found],
                         [("Docker volume pg", "/docker/pg/_data/base/1"),
                          ("data of the Docker container web", "/srv/web")])

    def test_a_disk_error_on_any_file_counts(self):
        path = str(self.source / "photo.jpg")
        for kind in ("absent", "incomplete"):
            self.assertEqual([item["what"] for item in self.judge([
                {"path": path, "kind": kind, "cause": "io", "error": "Input/output error"}])],
                ["read error of the disk"])

    def test_a_whole_folder_that_is_gone_counts_a_deleted_file_does_not(self):
        gone, small, linked = "/data/Photos", "/home/x/.note", "/mnt/data/Images"
        plan = {"paths": [gone, small, linked], "linked_from": {linked: "/home/x/Images"},
                "by_root": [{"path": gone, "files": 900}, {"path": small, "files": 1}, {"path": linked, "files": 0}]}
        found = self.judge([{"path": path, "kind": "absent", "cause": "vanished", "error": "e"}
                            for path in (gone, small, linked)], plan=plan)
        self.assertEqual([item["path"] for item in found], [gone, linked])

    def test_the_result_the_list_and_the_launcher_say_it(self):
        """The folder chosen at the analysis is no longer there when the copy starts."""
        photos = self.root / "Photos"
        photos.mkdir()
        for number in range(3):
            (photos / f"{number}.jpg").write_text("x")
        sources = [self.source, photos]
        cache = factory.inventory(sources, factory.report())
        photos.rename(self.root / "unplugged-disk")
        result = factory.create(sources, self.destination, cache=cache)
        self.assertEqual([(item["what"], item["path"]) for item in result["essential_failures"]],
                         [("chosen item, missing entirely", str(photos))])
        self.assertTrue(result["verified"])                    # the archive itself is sound
        self.assertFalse(result["essential_data_complete"])
        self.assertIn("## IMPORTANT: chosen data, missing or damaged", self.info(result, "NOT-INCLUDED.md"))
        self.assertFalse(json.loads(self.info(result, "manifest-summary.json"))["essential_data_complete"])
        shown = subprocess.run(["bash", str(Path(result["directory"]) / "RESTORE.sh")], input="7\n", text=True,
                               capture_output=True, timeout=30,
                               env={"PATH": "/usr/bin:/bin", "HOME": str(self.root), "LANG": "C.UTF-8"})
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("IMPORTANT: 1 chosen item(s) missing", shown.stdout)

    def test_a_complete_package_says_so(self):
        result = factory.create([self.source], self.destination)
        self.assertEqual((result["essential_failures"], result["essential_data_complete"]), ([], True))
        self.assertNotIn("IMPORTANT", self.info(result, "NOT-INCLUDED.md"))

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_folder_that_refuses_to_be_read_does_not_stop_the_others(self):
        """An encrypted folder of another account, for instance: even root may be refused."""
        closed = self.root / "vault"
        (closed / "open").mkdir(parents=True)
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o755)
        cache = factory.inventory([self.source], factory.report())
        cache["root_groups"]["personal_data"].append(str(closed / "open"))
        cache["root_is_dir"][str(closed / "open")] = True
        result = factory.create([], self.destination, cache=cache)
        self.assertEqual([(item["what"], item["path"]) for item in result["essential_failures"]],
                         [("chosen item, missing entirely", str(closed / "open"))])
        listing = subprocess.run(["tar", "--zstd", "-tf", result["archive"]], capture_output=True, text=True)
        self.assertIn("letter.txt", listing.stdout)


class DockerCreationTests(Folder):
    def setUp(self):
        super().setUp()
        self.volume = self.root / "volumes/pg/_data"
        self.volume.mkdir(parents=True)
        (self.volume / "base").write_text("data")
        self.docker = {
            "available": True, "volumes": ["pg"],
            "volume_inspect": [{"Name": "pg", "Mountpoint": str(self.volume)}],
            "container_inspect": [{"Name": "/base", "State": {"Running": True},
                                   "Mounts": [{"Type": "volume", "Name": "pg"}]}]}
        self.log = []

    def create(self, table, **more):
        return factory.create([self.volume], self.destination, docker=self.docker, table=table, log=self.log,
                              category="docker_images", options={"docker_images": True}, **more)

    def test_no_answer_from_docker_stops_before_the_password(self):
        with self.assertRaisesRegex(RuntimeError, "does not answer.*Nothing was copied"), \
                mock.patch.object(factory, "start_helper", side_effect=AssertionError("password asked for")):
            self.create({("docker", "ps"): (1, "", "Cannot connect to the Docker daemon")})
        self.assertEqual(self.packages(), [])

    def test_a_container_started_since_the_analysis_is_stopped_too(self):
        state = {"running": {"new"}}

        def stop(args):
            state["running"].discard(args[-1])
            return 0, "", ""

        def start(args):
            state["running"].add(args[-1])
            return 0, "", ""

        result = self.create({
            ("docker", "ps"): lambda _args: (0, "".join(f"{name}\n" for name in state["running"]), ""),
            ("docker", "inspect", "new"): (0, json.dumps([{
                "Name": "/new", "State": {"Running": True}, "Mounts": [{"Type": "volume", "Name": "pg"}]}]), ""),
            ("docker", "stop"): stop, ("docker", "start"): start})
        self.assertIn(["docker", "stop", "--time", "30", "new"], self.log)
        self.assertEqual(state["running"], {"new"})
        self.assertTrue(result["essential_data_complete"], result["essential_failures"])

    def test_a_container_using_a_volume_unknown_to_the_analysis_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "volume created since the analysis"):
            self.create({("docker", "ps"): (0, "new\n", ""),
                         ("docker", "inspect"): (0, json.dumps([{
                             "Name": "/new", "State": {}, "Mounts": [{"Type": "volume", "Name": "other"}]}]), "")})
        self.assertEqual(self.packages(), [])

    def test_a_container_restarted_during_the_copy_is_reported(self):
        """A supervisor started it again: its volume was read while it changed."""
        result = self.create({("docker", "ps"): (0, "base\n", "")})
        self.assertEqual([item["what"] for item in result["essential_failures"]], ["data of the Docker container base"])

    def docker_with(self, **behaviour):
        """A small Docker that remembers what runs; behaviour: name of the verb → answer(name, running)."""
        running = {"base"}

        def answer(verb):
            def run(args):
                name = args[-1]
                if verb in behaviour:
                    found = behaviour[verb](name, running)
                    if found:
                        return found
                (running.discard if verb == "stop" else running.add)(name)
                return 0, "", ""
            return run
        return running, {("docker", "ps"): lambda _args: (0, "".join(f"{name}\n" for name in sorted(running)), ""),
                         ("docker", "stop"): answer("stop"), ("docker", "start"): answer("start")}

    def test_a_container_that_stays_down_does_not_spoil_a_sound_package(self):
        """The copy was read while it was stopped: the package is good, this computer needs a command."""
        _running, table = self.docker_with(start=lambda _name, _running: (1, "", "port is already allocated"))
        result = self.create(table)
        self.assertEqual(result["containers_to_restart"], [{"name": "base", "error": "port is already allocated"}])
        self.assertTrue(result["verified"] and result["essential_data_complete"])
        package = Path(result["directory"])
        self.assertFalse((package / "INCOMPLETE.txt").exists())
        self.assertTrue((package / "RESTORE-INFO/SHA256SUMS.txt").is_file())
        self.assertEqual(engine.containers_down_text(result["containers_to_restart"]).splitlines(), [
            "A Docker container of this computer has not been running since it was stopped for the copy:",
            "• base: port is already allocated", "To start again: docker start base"])

    def test_containers_that_need_each_other_all_come_back(self):
        self.docker["container_inspect"].append({
            "Name": "/web", "State": {"Running": True}, "Mounts": [{"Type": "volume", "Name": "pg"}]})
        for first in ("web", "base"):
            with self.subTest(needed_first=first):
                other = {"web": "base", "base": "web"}[first]
                running, table = self.docker_with(start=lambda name, running: (
                    (1, "", "cannot join network of a non running container")
                    if name == other and first not in running else None))
                running.add("web")
                result = self.create(table)
                self.assertEqual((result["containers_to_restart"], running), ([], {"base", "web"}))
                for package in self.packages():
                    package.rename(self.root / f"done-{first}")

    def test_a_container_that_stops_again_is_named(self):
        _running, table = self.docker_with(start=lambda _name, _running: (0, "", ""))  # started, dead at once
        self.assertEqual(self.create(table)["containers_to_restart"],
                         [{"name": "base", "error": "started again, then stopped again"}])

    def test_a_container_docker_would_delete_is_never_stopped(self):
        """docker run --rm: stopping it deletes it."""
        self.docker["container_inspect"][0]["HostConfig"] = {"AutoRemove": True}
        _running, table = self.docker_with()
        with self.assertRaisesRegex(RuntimeError, "“--rm”: base.*Nothing was copied or stopped"), \
                mock.patch.object(factory, "start_helper", side_effect=AssertionError("password asked for")):
            self.create(table)
        self.assertNotIn("stop", [args[1] for args in self.log])
        self.assertEqual(self.packages(), [])
        # Without copied data, or already stopped, it is not concerned.
        for change in ({"Mounts": [{"Type": "bind", "Source": "/proc/1"}]}, {"State": {"Running": False}}):
            engine.refuse_containers_lost_when_stopped(
                {"container_inspect": [{**self.docker["container_inspect"][0], **change}]})

    def test_docker_silent_after_the_copy_leaves_a_doubt_that_is_said(self):
        with mock.patch.object(engine, "command", return_value=(1, "", "stopped")):
            found = engine.restarted_during_copy(["base"])
        self.assertEqual([item["what"] for item in found], ["Docker data"])
        self.assertNotIn("Nothing was copied", found[0]["error"])
        self.assertEqual(engine.restarted_during_copy([]), [])

    def test_a_container_that_does_not_come_back_is_named_with_the_first_error(self):
        with self.assertRaisesRegex(RuntimeError, "(?s)copy impossible.*has not been running.*base: refused.*docker start base"):
            self.create({("docker", "ps"): (0, "base\n", ""), ("docker", "start"): (1, "", "refused")},
                        patches=[mock.patch.object(engine, "create_archive_as_root",
                                                   side_effect=RuntimeError("copy impossible"))])
        self.assertEqual(self.packages(), [])

    def test_cancelling_stays_a_cancellation_when_a_container_does_not_come_back(self):
        with self.assertRaisesRegex(engine.BackupCancelled, "has not been running since it was stopped"):
            self.create({("docker", "ps"): (0, "base\n", ""), ("docker", "start"): (1, "", "refused")},
                        patches=[mock.patch.object(engine, "create_archive_as_root",
                                                   side_effect=engine.BackupCancelled("Creation cancelled."))])


class VirtualMachineCreationTests(Folder):
    def setUp(self):
        super().setUp()
        self.disk = self.root / "images/win11.qcow2"
        self.disk.parent.mkdir()
        self.disk.write_bytes(b"QFI\xfb" + b"x" * 1000)
        self.vm = {"available": True, "guests": ["win11"],
                   "disk_files": [{"guest": "win11", "path": str(self.disk)}]}

    def create(self, table):
        return factory.create([self.disk.parent], self.destination, vm=self.vm, category="vm_disks",
                              options={"vm_disks": True},
                              table={("virsh", "domstate"): (0, "shut off\n", ""), **table})

    def test_a_guest_put_to_sleep_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "is suspended"):
            self.create({("virsh", "dominfo"): (0, "State: shut off\nManaged save:   yes\n", "")})
        self.assertEqual(self.packages(), [])

    def test_a_running_guest_the_analysis_does_not_know_is_refused(self):
        rows = f" Type   Device   Target   Source\n---\n file   disk     vda      {self.disk.parent}/other.qcow2\n"
        with self.assertRaisesRegex(RuntimeError, "'other' is running"):
            self.create({("virsh", "list", "--name"): (0, "other\n", ""), ("virsh", "domblklist"): (0, rows, "")})
        self.assertEqual(self.packages(), [])

    def test_a_running_guest_whose_disks_are_elsewhere_does_not_matter(self):
        rows = " file   disk     vda      /elsewhere/other.qcow2\n"
        result = self.create({("virsh", "list", "--name"): (0, "other\n", ""),
                              ("virsh", "domblklist"): (0, rows, "")})
        self.assertTrue(result["essential_data_complete"])

    def test_disks_that_are_not_files_are_named(self):
        xml = """<domain><name>nas</name><devices>
          <disk type='block' device='disk'><source dev='/dev/sdb1'/><target dev='vda'/></disk>
          <disk type='network' device='disk'><source protocol='rbd' name='pool/image'/><target dev='vdb'/></disk>
          <disk type='volume' device='disk'><source pool='default' volume='nas.qcow2'/><target dev='vdc'/></disk>
          <disk type='volume' device='disk'><source pool='lvm' volume='nas'/><target dev='vdd'/></disk>
          <disk type='block' device='cdrom'><source dev='/dev/sr0'/><target dev='sda'/></disk>
          </devices></domain>"""
        paths = {"nas.qcow2": "/images/nas.qcow2\n", "nas": "/dev/vg/nas\n"}
        run = factory.answers({
            ("virsh", "list", "--all"): (0, "nas\n", ""), ("virsh", "dumpxml"): (0, xml, ""),
            ("virsh", "uri"): (0, "qemu:///system\n", ""),
            ("virsh", "vol-path"): lambda args: (0, paths[args[-1]], "")})
        with mock.patch.object(engine.shutil, "which", side_effect=lambda name: name == "virsh" and "/usr/bin/virsh"), \
                mock.patch.object(engine, "HOME", self.root), mock.patch.object(engine, "command", side_effect=run):
            found = engine.vm_inventory()
        self.assertEqual([item["path"] for item in found["disk_files"]], ["/images/nas.qcow2"])
        self.assertEqual([(item["target"], item["type"], item["source"]) for item in found["uncopied_disks"]],
                         [("vda", "block", "/dev/sdb1"), ("vdb", "network", "pool/image"), ("vdd", "volume", "nas")])
        self.assertEqual(found["connection"], "qemu:///system")

    def test_guests_of_the_other_connection_are_named_without_starting_it(self):
        definitions = self.root / ".config/libvirt/qemu"
        definitions.mkdir(parents=True)
        (definitions / "boxes.xml").write_text("<domain/>")
        self.assertEqual(engine.guests_of_other_connection("qemu:///system", self.root), ["boxes"])
        self.assertEqual(engine.guests_of_other_connection("qemu:///session", self.root, definitions), ["boxes"])
        self.assertEqual(engine.guests_of_other_connection("", self.root), [])


class PackageFolderTests(Folder):
    def test_a_folder_made_by_another_window_is_neither_used_nor_deleted(self):
        class Clock(engine.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 25, 10, 0, 0, tzinfo=tz)

        other = self.destination / "Mint-Migration-20261225-100000"
        other.mkdir()
        (other / "mint-migration.tar.zst.partial").write_text("the one of the other window")
        sent = []
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            factory.create([self.source], self.destination, patches=[
                mock.patch.object(engine, "datetime", Clock),
                mock.patch.object(engine, "guard_session", side_effect=lambda _p, folders, _c: sent.extend(folders))])
        self.assertEqual([item.name for item in other.iterdir()], ["mint-migration.tar.zst.partial"])
        self.assertNotIn(other, sent)

    def test_the_request_must_come_from_the_account_pkexec_names(self):
        request = {"stage": str(self.root), "roots": [], "archive": str(self.destination / "a"), "warnings": "w",
                   "owner_uid": os.getuid(), "owner_gid": os.getgid(), "compression": "standard"}
        with mock.patch.dict(os.environ, {"PKEXEC_UID": str(os.getuid() + 1)}), \
                self.assertRaisesRegex(RuntimeError, "is not the one that gave the administrator authorisation"):
            privileged_archive._archive_request(request)

    def test_a_profile_name_that_is_not_utf8_does_not_spoil_the_package(self):
        """Its summary could not be written, and the whole package was marked incomplete."""
        change = [{"application": "Firefox", "files": ["caf\udce9.sqlite"], "count": 1}]
        result = factory.create([self.source], self.destination, patches=[
            mock.patch.object(engine.open_applications, "changed_profile_files", return_value=change)])
        self.assertFalse((Path(result["directory"]) / "INCOMPLETE.txt").exists())
        self.assertEqual(json.loads(self.info(result, "manifest-summary.json"))["profile_changes"], change)


if __name__ == "__main__":
    unittest.main()
