import io
import io
import json
import os
import subprocess
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import mock_open, patch

import engine


class RedTeamChallengeTests(unittest.TestCase):
    def test_running_bind_only_container_is_stopped_while_source_is_snapshotted(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-bind-running-") as temp:
            base = Path(temp)
            stage = base / "stage"
            stage.mkdir()
            (base / "db-data").mkdir()
            docker = {
                "available": True,
                "containers": ["live-db\tpostgres:latest\trunning"],
                "images": [],
                "volumes": [],
                "networks": [],
                "container_inspect": [{
                    "Name": "/live-db",
                    "State": {"Running": True},
                    "Mounts": [{
                        "Type": "bind",
                        "Source": str(base / "db-data"),
                        "Destination": "/var/lib/postgresql/data",
                        "RW": True
                    }]
                }],
                "volume_inspect": [],
                "warnings": []
            }
            commands = []
            def fake_command(args, timeout=60, binary=False):
                commands.append(list(args))
                if args[0] == "findmnt":
                    return 0, "/\n", ""
                return 0, "", ""
            with patch.object(engine, "command", side_effect=fake_command):
                result = engine.export_docker(
                    stage, {"docker": docker}, options={"docker_images": True},
                    defer_restart=True
                )
            stopped = any(cmd[:2] == ["docker", "stop"] for cmd in commands)
            restarted_too_early = any(cmd[:2] == ["docker", "start"] for cmd in commands)
            self.assertTrue(
                stopped,
                "Bind-only running container was not stopped; its data may change during the privileged archive."
            )
            self.assertFalse(restarted_too_early, "Container restarted before the filesystem archive completed.")
            self.assertIn("live-db", result.get("containers_stopped", []))

    def test_named_volume_stop_failure_aborts_and_restarts_previously_stopped_containers(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-volume-stop-failure-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            volume_one=base/"vol-one"
            volume_two=base/"vol-two"
            volume_one.mkdir()
            volume_two.mkdir()
            docker={
                "available":True,
                "containers":["container-one","container-two"],
                "images":[],"volumes":["volume-one","volume-two"],
                "networks":[],
                "container_inspect":[
                    {"Name":"/container-one","State":{"Running":True},
                     "Mounts":[{"Type":"volume","Name":"volume-one","Destination":"/data"}]},
                    {"Name":"/container-two","State":{"Running":True},
                     "Mounts":[{"Type":"volume","Name":"volume-two","Destination":"/data"}]}
                ],
                "volume_inspect":[
                    {"Name":"volume-one","Mountpoint":str(volume_one)},
                    {"Name":"volume-two","Mountpoint":str(volume_two)}
                ],
                "warnings":[]
            }
            stopped=[]
            started=[]
            def fake_command(args,timeout=60,binary=False):
                if args[0:2]==["docker","stop"]:
                    name=args[-1]
                    if name=="container-two":
                        return 1,"","stop refused"
                    stopped.append(name)
                    return 0,"",""
                if args[0:2]==["docker","start"]:
                    started.append(args[-1])
                    return 0,"",""
                return 0,"",""
            with patch.object(engine,"command",side_effect=fake_command):
                with self.assertRaisesRegex(RuntimeError,"consistent backup is cancelled"):
                    engine.export_docker(stage,{"docker":docker},
                                         options={"docker_images":True},defer_restart=True)
            self.assertEqual(stopped,["container-one"])
            self.assertEqual(started,["container-one"],
                             "The first container stopped successfully was not restarted after second stop failed.")

    def test_backup_roots_removes_parent_bind_root_and_child_home_duplicate(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-nested-roots-") as temp:
            base=Path(temp)
            home=base/"shared"/"user"
            home.mkdir(parents=True)
            bind_parent=base/"shared"
            docker={
                "available":True,"containers":["app"],"images":[],"volumes":[],
                "networks":[],
                "container_inspect":[{
                    "Name":"/app","State":{"Running":False},
                    "Mounts":[{"Type":"bind","Source":str(bind_parent),"Destination":"/data"}]
                }],
                "volume_inspect":[],"warnings":[]
            }
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"docker_inventory",return_value=docker):
                    roots=engine.backup_roots({
                    "vm_disks":False,
                    "waydroid_data":False,"docker_images":True
                })
            resolved=[Path(root).resolve() for root in roots]
            self.assertIn(bind_parent.resolve(),resolved)
            self.assertNotIn(home.resolve(),resolved,
                             "A bind parent and its home child were both planned, double-counting the same files.")

    def test_missing_bind_source_is_not_silently_dropped_from_plan(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-bind-missing-plan-") as temp:
            missing=Path(temp)/"bind-source-disappeared"
            docker={
                "available":True,"containers":["app"],"images":[],"volumes":[],
                "networks":[],
                "container_inspect":[{
                    "Name":"/app","State":{"Running":True},
                    "Mounts":[{"Type":"bind","Source":str(missing),"Destination":"/data"}]
                }],
                "volume_inspect":[],"warnings":[]
            }
            with patch.object(engine,"docker_inventory",return_value=docker):
                roots=engine.backup_roots({
                    "vm_disks":False,
                    "waydroid_data":False,"docker_images":True
                })
            self.assertIn(missing,roots,
                          "A Docker-reported bind source was silently removed because it was not stat-able.")

    def test_socket_bind_is_not_archived_and_does_not_stop_container(self):
        import socket
        with tempfile.TemporaryDirectory(prefix="mm-redteam-bind-socket-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            sock_path=base/"service.sock"
            listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            listener.bind(str(sock_path))
            try:
                docker={
                    "available":True,"containers":["api"],"images":[],"volumes":[],
                    "networks":[],
                    "container_inspect":[{
                        "Name":"/api","State":{"Running":True},
                        "Mounts":[{"Type":"bind","Source":str(sock_path),"Destination":"/run/service.sock"}]
                    }],
                    "volume_inspect":[],"warnings":[]
                }
                commands=[]
                def fake_command(args,timeout=60,binary=False):
                    commands.append(list(args))
                    return 0,"/\\n",""
                with patch.object(engine,"command",side_effect=fake_command):
                    result=engine.export_docker(stage,{"docker":docker},
                                                options={"docker_images":True},defer_restart=True,
                                                planned_roots=[])
                self.assertFalse(any(cmd[:2]==["docker","stop"] for cmd in commands))
                self.assertEqual(result.get("containers_stopped"),[])
                self.assertTrue(any("socket or device that is not persistent" in warning
                                    for warning in result["warnings"]))
                manifest=json.loads((stage/"migration"/"docker"/"bind-mounts.json").read_text())
                self.assertEqual(manifest,[])
            finally:
                listener.close()

    def test_socket_entry_inside_user_tree_is_skipped_with_warning(self):
        import socket
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-home-socket-") as temp:
            base=Path(temp)
            source=base/"home"
            source.mkdir()
            (source/"ordinary.txt").write_text("keep this")
            sock_path=source/"agent.sock"
            listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            listener.bind(str(sock_path))
            try:
                stage=base/"stage"
                (stage/"migration").mkdir(parents=True)
                archive=base/"socket-tree.tar.zst"
                warnings=base/"warnings.json"
                privileged_archive.create_archive(
                    stage,[source],archive,warnings,os.getuid(),os.getgid(),"standard")
                listing=subprocess.run(["tar","--zstd","-tf",str(archive)],
                                       capture_output=True,text=True,check=True).stdout
                self.assertIn("ordinary.txt",listing)
                self.assertNotIn("agent.sock",listing)
                items=json.loads(warnings.read_text())
                self.assertTrue(any("Unix socket" in item["error"] for item in items))
            finally:
                listener.close()

    def test_bind_source_missing_from_stale_backup_plan_aborts_before_stopping(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-bind-plan-stale-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            source=base/"bind-data"
            source.mkdir()
            docker={
                "available":True,"containers":["bind-db"],"images":[],"volumes":[],
                "networks":[],
                "container_inspect":[{
                    "Name":"/bind-db","State":{"Running":True},
                    "Mounts":[{"Type":"bind","Source":str(source),"Destination":"/data"}]
                }],
                "volume_inspect":[],"warnings":[]
            }
            commands=[]
            def fake_command(args,timeout=60,binary=False):
                commands.append(list(args))
                if args[0]=="findmnt":
                    return 0,"/\\n",""
                return 0,"",""
            with patch.object(engine,"command",side_effect=fake_command):
                with self.assertRaisesRegex(RuntimeError,"Docker bind mount.*missing from the backup plan"):
                    engine.export_docker(stage,{"docker":docker},
                                         options={"docker_images":True},defer_restart=True,
                                         planned_roots=[])
            self.assertFalse(any(args[:2]==["docker","stop"] for args in commands))

    def test_symlink_directory_root_cannot_bypass_sensitive_file_exclusions(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-symlink-sensitive-tree-") as temp:
            base=Path(temp)
            actual=base/"etc"
            actual.mkdir()
            (actual/"shadow").write_text("SECRET-HASH-MUST-NOT-BE-ARCHIVED")
            (actual/"gshadow").write_text("SECRET-GROUP-HASH")
            (actual/"machine-id").write_text("machine-secret-id")
            (actual/"safe.conf").write_text("safe=true")
            alias=base/"external-config-root"
            alias.symlink_to(actual,target_is_directory=True)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"symlink-sensitive.tar.zst"
            warnings=base/"warnings.json"
            privileged_archive.create_archive(
                stage,[alias],archive,warnings,os.getuid(),os.getgid(),"standard")
            listing=subprocess.run(["tar","--zstd","-tf",str(archive)],
                                   capture_output=True,text=True,check=True).stdout.splitlines()
            names="\\n".join(listing)
            self.assertIn("external-config-root/safe.conf",names)
            for secret in ("shadow","gshadow","machine-id"):
                self.assertNotIn(
                    f"external-config-root/{secret}",names,
                    f"Directory symlink alias bypassed the exclusion for {secret}."
                )

    def test_named_volume_missing_mountpoint_aborts_before_stopping_any_container(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-volume-mountpoint-missing-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            docker={
                "available":True,"containers":["db"],"images":[],
                "volumes":["db-data"],"networks":[],
                "container_inspect":[{
                    "Name":"/db","State":{"Running":True},
                    "Mounts":[{"Type":"volume","Name":"db-data","Destination":"/var/lib/db"}]
                }],
                "volume_inspect":[{"Name":"db-data","Mountpoint":str(base/"missing-volume-mountpoint")}],
                "warnings":[]
            }
            commands=[]
            def fake_command(args,timeout=60,binary=False):
                commands.append(args)
                return 0,"",""
            with patch.object(engine,"command",side_effect=fake_command):
                with self.assertRaisesRegex(RuntimeError,"Mount point of the Docker volume"):
                    engine.export_docker(stage,{"docker":docker},
                                         options={"docker_images":True},defer_restart=True)
            self.assertFalse(any(args[:2]==["docker","stop"] for args in commands),
                             "A container should not be stopped if its volume cannot be archived.")

    def test_bind_stop_failure_aborts_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-stop-failure-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            docker={
                "available":True,"containers":["busy-db"],"images":[],"volumes":[],
                "networks":[],"volume_inspect":[],
                "container_inspect":[{
                    "Name":"/busy-db","State":{"Running":True},
                    "Mounts":[{"Type":"bind","Source":str(base/"db"),"Destination":"/data"}]
                }],
                "warnings":[]
            }
            def fake_command(args,timeout=60,binary=False):
                if args[0]=="findmnt":
                    return 0,"/",""
                if args[:2]==["docker","stop"]:
                    return 1,"","permission denied"
                if args[:2]==["docker","start"]:
                    return 0,"",""
                return 0,"",""
            with patch.object(engine,"command",side_effect=fake_command):
                with self.assertRaisesRegex(RuntimeError,"consistent backup is cancelled"):
                    engine.export_docker(stage,{"docker":docker},
                                         options={"docker_images":True},defer_restart=True)

    def test_create_backup_restarts_bind_container_if_archiver_fails(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-restart-after-fail-") as temp:
            base=Path(temp)
            source=base/"source"
            destination=base/"destination"
            source.mkdir()
            destination.mkdir()
            plan={
                "paths":[str(source)],"files":1,"directories":1,"bytes":10,
                "symlinks":0,"unreadable":0,"human_size":"10 o",
                "compression_benchmark":{"profiles":{}},
                "compression_estimates":{
                    "standard":{"required_free_bytes":0,"archive_bytes":1,
                                "archive_human":"1 o","required_free_human":"1 o",
                                "estimated_duration":"1 s","ratio":0.5}
                }
            }
            started=[]
            def fake_command(args,timeout=60,binary=False):
                if args[:2]==["docker","start"]:
                    started.append(args[2])
                return 0,"",""
            def prepare_stage(stage,report):
                (stage/"migration").mkdir(parents=True,exist_ok=True)
            with patch.object(engine,"filesystem_type",return_value="ext4"), \
                 patch.object(engine,"backup_roots",return_value=[source]), \
                 patch.object(engine,"backup_plan",return_value=plan), \
                 patch.object(engine,"scan_system",return_value={"docker":{"available":True}}), \
                 patch.object(engine,"export_docker",return_value={
                     "warnings":[],"containers_stopped":["live-db"]
                 }), \
                 patch.object(engine,"write_metadata",side_effect=prepare_stage), \
                 patch.object(engine, "start_privileged_archive_session", return_value=None), \
                 patch.object(engine,"create_archive_as_root",
                              side_effect=RuntimeError("simulated privileged archive failure")), \
                 patch.object(engine,"command",side_effect=fake_command):
                with self.assertRaisesRegex(RuntimeError,"simulated privileged archive failure"):
                    engine.create_backup(destination,{"compression_profile":"standard"})
            self.assertIn("live-db",started,
                          "Stopped bind-mounted container was not restarted after archive failure.")
            self.assertEqual(list(destination.glob("Mint-Migration-*")),[])

    def test_home_archive_path_maps_through_ancestor_root(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-home-root-map-") as temp:
            base=Path(temp)
            source_home=base/"users"/"tester"
            source_home.mkdir(parents=True)
            parent=base/"users"
            self.assertEqual(
                engine.archive_member_path_for(source_home,[parent]),
                str(parent).lstrip("/")+"/tester"
            )

    def test_tar_symlink_member_cannot_write_outside_extraction_root(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-tar-symlink-") as temp:
            base = Path(temp)
            archive = base / "hostile.tar"
            extract = base / "extract"
            outside = base / "outside"
            extract.mkdir()
            outside.mkdir()
            with tarfile.open(archive, "w") as tf:
                link = tarfile.TarInfo("home/source-user/escape")
                link.type = tarfile.SYMTYPE
                link.linkname = "../../../../../outside"
                tf.addfile(link)
                data = b"should-not-escape"
                member = tarfile.TarInfo("home/source-user/escape/pwned.txt")
                member.size = len(data)
                tf.addfile(member, io.BytesIO(data))
            result = subprocess.run(
                ["tar", "--same-owner", "--numeric-owner", "-xf", str(archive), "-C", str(extract)],
                text=True, capture_output=True, check=False
            )
            self.assertFalse((outside / "pwned.txt").exists())
            self.assertNotEqual(result.returncode, 0, "GNU tar unexpectedly accepted a symlink traversal.")

    def test_root_disappearing_after_inventory_is_reported_not_silently_skipped(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-root-vanished-") as temp:
            base=Path(temp)
            root=base/"source-root"
            root.mkdir()
            (root/"important.txt").write_text("planned-for-backup")
            archived_roots=[str(root)]
            root.joinpath("important.txt").unlink()
            root.rmdir()
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"vanished.tar.zst"
            warnings=base/"warnings.json"
            result=privileged_archive.create_archive(
                stage,archived_roots,archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            warning_items=json.loads(warnings.read_text())
            self.assertTrue(any("Backup root missing" in item["error"]
                                for item in warning_items),
                            "A source root disappeared after inventory without an explicit warning.")
            self.assertEqual(result["warnings"],len(warning_items))
            self.assertEqual(result["files"],0)

    def test_symlink_root_inventory_counts_the_root_link(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-root-link-inventory-") as temp:
            base=Path(temp)
            real_dir=base/"real-data"
            (real_dir/"nested").mkdir(parents=True)
            (real_dir/"one.bin").write_bytes(b"A"*1024)
            (real_dir/"nested"/"two.bin").write_bytes(b"B"*2048)
            dir_link=base/"data-link"
            dir_link.symlink_to(real_dir,target_is_directory=True)
            real_file=base/"disk.img"
            real_file.write_bytes(b"C"*4096)
            file_link=base/"disk-link.img"
            file_link.symlink_to(real_file)
            for link in (dir_link,file_link):
                report=engine.walk_inventory([link])
                self.assertEqual(report["symlinks"],1,
                                 "A root symlink was omitted from the symlink inventory.")
                self.assertGreater(report["files"],0)
                self.assertGreater(report["bytes"],0)

    def test_hardlinks_fifo_permissions_timestamps_and_owner_roundtrip(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-unix-metadata-") as temp:
            base=Path(temp)
            source=base/"source"
            source.mkdir()
            first=source/"primary.dat"
            first.write_bytes(b"same-inode-content")
            os.chmod(first,0o640)
            timestamp_ns=1_700_000_000_123_456_789
            os.utime(first,ns=(timestamp_ns,timestamp_ns))
            second=source/"secondary.dat"
            os.link(first,second)
            fifo=source/"queue.pipe"
            os.mkfifo(fifo,0o620)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"metadata.tar.zst"
            warnings=base/"warnings.json"
            privileged_archive.create_archive(
                stage,[source],archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            decoded=subprocess.run(["zstd","-dc",str(archive)],
                                   capture_output=True,check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(decoded),mode="r:") as tf:
                a=tf.getmember(str(first).lstrip("/"))
                b=tf.getmember(str(second).lstrip("/"))
                q=tf.getmember(str(fifo).lstrip("/"))
                if a.islnk():       # the first of the two that the disk lists holds the content
                    a,b=b,a
                self.assertTrue(a.isreg())
                self.assertTrue(b.islnk(),"Hardlink identity was not preserved in the archive.")
                self.assertEqual(b.linkname,a.name)
                self.assertTrue(q.isfifo())
                self.assertEqual(a.mode & 0o7777,0o640)
                self.assertEqual(a.uid,os.getuid())
                self.assertEqual(a.gid,os.getgid())
                self.assertAlmostEqual(a.mtime,timestamp_ns/1_000_000_000,places=3)
            dest=base/"restore"
            dest.mkdir()
            restored=subprocess.run(
                ["tar","--same-owner","--numeric-owner","--acls","--xattrs",
                 "--xattrs-include=*","-xf",str(archive),"-C",str(dest)],
                capture_output=True,text=True,check=False
            )
            self.assertEqual(restored.returncode,0,restored.stderr)
            a=dest/str(first).lstrip("/")
            b=dest/str(second).lstrip("/")
            q=dest/str(fifo).lstrip("/")
            self.assertEqual(a.stat().st_ino,b.stat().st_ino)
            self.assertEqual(stat.S_IMODE(a.stat().st_mode),0o640)
            self.assertEqual(a.stat().st_uid,os.getuid())
            self.assertEqual(a.stat().st_gid,os.getgid())
            self.assertEqual(a.stat().st_mtime_ns,timestamp_ns)
            self.assertTrue(stat.S_ISFIFO(q.stat().st_mode))
            self.assertEqual(stat.S_IMODE(q.stat().st_mode),0o620)

    def test_regular_file_mutated_during_tar_add_is_reported(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-mutating-file-") as temp:
            base=Path(temp)
            source=base/"live-config.ini"
            source.write_text("initial-content")
            archive=base/"mutating.tar"
            warnings=[]
            original_add=tarfile.TarFile.addfile
            mutated=False
            def add_then_mutate(tf,member,fileobj=None):
                nonlocal mutated
                result=original_add(tf,member,fileobj)
                if not mutated:
                    with open(source,"a",encoding="utf-8") as stream:
                        stream.write("-changed-during-copy")
                    mutated=True
                return result
            with tarfile.open(archive,"w",format=tarfile.PAX_FORMAT) as tf, \
                 unittest.mock.patch.object(tarfile.TarFile,"addfile",new=add_then_mutate):
                privileged_archive.add_path(tf,source,str(source).lstrip("/"),warnings)
            self.assertTrue(mutated)
            self.assertTrue(any("changed while it was archived" in item["error"]
                                for item in warnings),
                            "The archive helper did not flag a source file changed during copy.")

    def test_restore_tar_blocks_hardlink_and_symlink_path_traversal(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-tar-paths-") as temp:
            base=Path(temp)
            extract=base/"extract"
            outside=base/"outside"
            extract.mkdir()
            outside.write_text("original-outside-content")
            hostile=base/"hostile.tar"
            with tarfile.open(hostile,"w") as tf:
                hard=tarfile.TarInfo("home/user/hardlink")
                hard.type=tarfile.LNKTYPE
                hard.linkname="../../../../outside"
                tf.addfile(hard)
                sym=tarfile.TarInfo("home/user/symlink")
                sym.type=tarfile.SYMTYPE
                sym.linkname="../../../../outside"
                tf.addfile(sym)
                escape=tarfile.TarInfo("../escaped.txt")
                payload=b"outside"
                escape.size=len(payload)
                tf.addfile(escape,io.BytesIO(payload))
                follow=tarfile.TarInfo("home/user/symlink/pwned.txt")
                follow.size=len(payload)
                tf.addfile(follow,io.BytesIO(payload))
            result=subprocess.run(
                ["tar","--same-owner","--numeric-owner","--acls","--xattrs",
                 "--xattrs-include=*","-xf",str(hostile),"-C",str(extract)],
                capture_output=True,text=True,check=False
            )
            self.assertNotEqual(result.returncode,0,
                                "GNU tar accepted the malicious path/hardlink archive.")
            self.assertEqual(outside.read_text(),"original-outside-content")
            self.assertFalse((base/"escaped.txt").exists())
            self.assertFalse((outside/"pwned.txt").exists())

    def test_unicode_newline_long_and_dash_prefixed_filenames_roundtrip(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-unusual-paths-") as temp:
            base=Path(temp)
            source=base/"source"
            source.mkdir()
            names=[
                "équipement vélo 🚲.txt",
                "ligne\\nbreak.ini",
                "-starts-with-dash.conf",
                "quote'and;semicolon.txt",
                "x"*180+".dat"
            ]
            expected={}
            for index,name in enumerate(names):
                data=f"payload-{index}-".encode("utf-8")*100
                (source/name).write_bytes(data)
                expected[name]=data
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"paths.tar.zst"
            warnings=base/"warnings.json"
            privileged_archive.create_archive(
                stage,[source],archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            decoded=subprocess.run(["zstd","-dc",str(archive)],
                                   capture_output=True,check=True).stdout
            dest=base/"restore"
            dest.mkdir()
            extraction=subprocess.run(
                ["tar","--same-owner","--numeric-owner","--acls","--xattrs",
                 "--xattrs-include=*","-xf",str(archive),"-C",str(dest)],
                capture_output=True,text=True,check=False
            )
            self.assertEqual(extraction.returncode,0,extraction.stderr)
            for name,data in expected.items():
                restored=dest/Path(str(source).lstrip("/"))/name
                self.assertTrue(restored.is_file(),f"Missing restored pathname: {name!r}")
                self.assertEqual(restored.read_bytes(),data)

    def test_symlink_root_cannot_bypass_sensitive_file_exclusions(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-exclusion-bypass-") as temp:
            base=Path(temp)
            source_dir=base/"etc"
            source_dir.mkdir()
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archives=[]
            for sensitive in ("shadow","gshadow","machine-id"):
                target=source_dir/sensitive
                target.write_text("must-not-be-archived")
                link=base/("alias-"+sensitive)
                link.symlink_to(target)
                archive=base/(sensitive+".tar.zst")
                warnings=base/(sensitive+"-warnings.json")
                privileged_archive.create_archive(
                    stage,[link],archive,warnings,os.getuid(),os.getgid(),"standard"
                )
                decoded=subprocess.run(["zstd","-dc",str(archive)],
                                       capture_output=True,check=True).stdout
                with tarfile.open(fileobj=io.BytesIO(decoded),mode="r:") as tf:
                    names=tf.getnames()
                self.assertNotIn(str(link).lstrip("/"),names,
                                 f"Symlink root bypassed explicit exclusion for {sensitive}.")
                archives.append(archive)
            self.assertEqual(len(archives),3)

    def test_archive_roundtrip_preserves_posix_acls_and_text_xattrs(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-acl-xattr-") as temp:
            base=Path(temp)
            source=base/"source"
            source.mkdir()
            payload=source/"settings.ini"
            payload.write_text("[qa]\\nvalue=preserved\\n")
            subprocess.run(["setfacl","-m","u:12345:r--",str(payload)],check=True)
            subprocess.run(["setfacl","-m","d:u:23456:r--",str(source)],check=True)
            os.setxattr(payload,"user.qa-label",b"migration-metadata")
            os.setxattr(payload,"user.binary-attr",bytes([0,255])+b"binary")
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"acl-xattr.tar.zst"
            warnings=base/"warnings.json"
            privileged_archive.create_archive(
                stage,[source],archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            decoded=subprocess.run(["zstd","-dc",str(archive)],
                                   capture_output=True,check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(decoded),mode="r:") as tf:
                file_member=tf.getmember(str(payload).lstrip("/"))
                dir_member=tf.getmember(str(source).lstrip("/"))
                self.assertIn("SCHILY.acl.access",file_member.pax_headers)
                self.assertIn("SCHILY.acl.default",dir_member.pax_headers)
                self.assertEqual(file_member.pax_headers["SCHILY.xattr.user.qa-label"],
                                 "migration-metadata")
            dest=base/"restore"
            dest.mkdir()
            extracted=subprocess.run(
                ["tar","--acls","--xattrs","--xattrs-include=*","-xf",str(archive),"-C",str(dest)],
                capture_output=True,text=True,check=False
            )
            self.assertEqual(extracted.returncode,0,extracted.stderr)
            restored=dest/str(source).lstrip("/")/"settings.ini"
            self.assertEqual(os.getxattr(restored,"user.qa-label"),b"migration-metadata")
            acl=subprocess.run(["getfacl","-cpn",str(restored)],capture_output=True,text=True,check=True).stdout
            default_acl=subprocess.run(["getfacl","-cpn",str(dest/str(source).lstrip("/"))],
                                       capture_output=True,text=True,check=True).stdout
            self.assertIn("user:12345:r--",acl)
            self.assertIn("default:user:23456:r--",default_acl)
            self.assertIn("Binary attribute not kept (user.binary-attr)",
                          Path(warnings).read_text())

    def test_sparse_files_remain_sparse_after_archive_and_restore(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-sparse-roundtrip-") as temp:
            base=Path(temp)
            source=base/"source"
            (source/"nested").mkdir(parents=True)
            partial=source/"vm-disk-partial.qcow2"
            with partial.open("wb") as stream:
                stream.truncate(128*1024*1024)
                stream.seek(64*1024*1024)
                stream.write(b"SPARSE-DISK-DATA"*262144)
            all_hole=source/"vm-disk-empty.qcow2"
            with all_hole.open("wb") as stream:
                stream.truncate(96*1024*1024)
            nested=source/"nested"/"vm-disk-nested.qcow2"
            with nested.open("wb") as stream:
                stream.truncate(64*1024*1024)
                stream.seek(8*1024*1024)
                stream.write(b"NESTED-EXTENT"*16384)

            candidates=[partial,all_hole,nested]
            for candidate in candidates:
                st=candidate.stat()
                self.assertLess(st.st_blocks*512,st.st_size*0.5,
                                f"Fixture filesystem did not create a sparse file: {candidate}")

            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"sparse.tar.zst"
            warnings=base/"warnings.json"
            result=privileged_archive.create_archive(
                stage,[source],archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            decoded=subprocess.run(["zstd","-dc",str(archive)],
                                   capture_output=True,check=True).stdout
            dest=base/"restore"
            dest.mkdir()
            with tarfile.open(fileobj=io.BytesIO(decoded),mode="r:") as tf:
                for candidate in candidates:
                    name=str(candidate).lstrip("/")
                    member=tf.getmember(name)
                    self.assertIsNotNone(member.sparse,
                                         f"Sparse map absent for {name}: {member.pax_headers}")
                    self.assertEqual(member.size,candidate.stat().st_size)
                tf.extractall(dest)

            for candidate in candidates:
                restored=dest/str(candidate).lstrip("/")
                self.assertEqual(restored.stat().st_size,candidate.stat().st_size)
                self.assertLess(restored.stat().st_blocks*512,restored.stat().st_size*0.5,
                                f"Restored file lost sparse allocation: {candidate}")
            self.assertEqual(
                (dest/str(partial).lstrip("/")).read_bytes()[64*1024*1024:64*1024*1024+32],
                b"SPARSE-DISK-DATA"*2
            )
            gnu_dest=base/"gnu-tar-restore"
            gnu_dest.mkdir()
            gnu_result=subprocess.run(
                ["tar","--same-owner","--numeric-owner","--acls","--xattrs",
                 "--xattrs-include=*","-xf",str(archive),"-C",str(gnu_dest)],
                capture_output=True,text=True,check=False
            )
            self.assertEqual(gnu_result.returncode,0,gnu_result.stderr)
            for candidate in candidates:
                gnu_file=gnu_dest/str(candidate).lstrip("/")
                self.assertLess(gnu_file.stat().st_blocks*512,gnu_file.stat().st_size*0.5,
                                f"GNU tar restore expanded sparse file: {candidate}")
            self.assertEqual(result["files"],3)
            self.assertEqual(result["bytes"],sum(p.stat().st_size for p in candidates))

    def test_symlink_file_root_archives_data_not_only_the_link(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-symlink-root-") as temp:
            base=Path(temp)
            payload=base/"actual-vm-disk.qcow2"
            data=b"VM-DISK-CONTENT"*4096
            payload.write_bytes(data)
            source_link=base/"vm-disk-link.qcow2"
            source_link.symlink_to(payload)
            inventory=engine.walk_inventory([source_link])
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"symlink-root.tar.zst"
            warnings=base/"warnings.json"
            result=privileged_archive.create_archive(
                stage,[source_link],archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            decoded=subprocess.run(["zstd","-dc",str(archive)],
                                   capture_output=True,check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(decoded),mode="r:") as tf:
                member=tf.getmember(str(source_link).lstrip("/"))
                self.assertTrue(member.isfile(),
                                "A symlink root was archived as a link instead of its target data.")
                self.assertEqual(member.size,len(data))
                self.assertEqual(tf.extractfile(member).read(),data)
            self.assertEqual(inventory["bytes"],result["bytes"],
                             "Inventory size and archive helper size disagree for a symlink root.")

    def test_symlink_directory_root_archives_entire_tree_and_matches_inventory(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-symlink-dir-") as temp:
            base=Path(temp)
            actual=base/"actual-data"
            (actual/"nested").mkdir(parents=True)
            (actual/"one.bin").write_bytes(b"A"*8192)
            (actual/"nested"/"two.bin").write_bytes(b"B"*16384)
            root_link=base/"linked-volume"
            root_link.symlink_to(actual,target_is_directory=True)
            inventory=engine.walk_inventory([root_link])
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"tree.tar.zst"
            warnings=base/"warnings.json"
            result=privileged_archive.create_archive(
                stage,[root_link],archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            decoded=subprocess.run(["zstd","-dc",str(archive)],
                                   capture_output=True,check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(decoded),mode="r:") as tf:
                members={m.name:m for m in tf.getmembers()}
                base_name=str(root_link).lstrip("/")
                self.assertIn(base_name+"/one.bin",members)
                self.assertIn(base_name+"/nested/two.bin",members)
                self.assertEqual(tf.extractfile(members[base_name+"/one.bin"]).read(),b"A"*8192)
                self.assertEqual(tf.extractfile(members[base_name+"/nested/two.bin"]).read(),b"B"*16384)
            self.assertEqual(inventory["files"],result["files"])
            self.assertEqual(inventory["bytes"],result["bytes"])

    def test_regular_file_root_is_counted_in_archive_statistics(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-file-root-stats-") as temp:
            base=Path(temp)
            source=base/"single.qcow2"
            source.write_bytes(b"standalone-vm-disk"*777)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"single.tar.zst"
            warnings=base/"warnings.json"
            result=privileged_archive.create_archive(
                stage,[source],archive,warnings,os.getuid(),os.getgid(),"standard"
            )
            self.assertEqual(result["files"],1)
            self.assertEqual(result["bytes"],source.stat().st_size)

    def test_output_directory_replacement_race_is_rejected_at_open_time(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-output-race-") as temp:
            base=Path(temp)
            output_dir=base/"output"
            output_dir.mkdir()
            output_path=privileged_archive.validate_output_path(
                output_dir/"archive.tar.zst",os.getuid(),os.getgid())
            moved=base/"output-original"
            output_dir.rename(moved)
            output_dir.symlink_to(Path("/tmp"),target_is_directory=True)
            try:
                with self.assertRaisesRegex(RuntimeError,"output folder.*refused"):
                    privileged_archive.create_output_file(
                        output_path,os.getuid(),os.getgid())
                self.assertFalse(Path("/tmp/archive.tar.zst").exists())
            finally:
                output_dir.unlink(missing_ok=True)

    def test_mount_info_for_path_decodes_ntfs_mountpoint_with_spaces(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-mountinfo-") as temp:
            base=Path(temp)
            mountpoint=base/"usb disk"
            target=mountpoint/"backup"
            target.mkdir(parents=True)
            escaped=str(mountpoint).replace(" ","\\040")
            mountinfo=(
                "36 25 0:35 / / rw,relatime - ext4 /dev/root rw\n"
                f"37 36 259:2 / {escaped} rw,nosuid,nodev - "
                "fuseblk /dev/sdb1 rw,user_id=0,group_id=0,allow_other\n"
            )
            with patch("builtins.open",mock_open(read_data=mountinfo)):
                result=privileged_archive.mount_info_for_path(target)
            self.assertIsNotNone(result)
            self.assertEqual(result[0],mountpoint)
            self.assertEqual(result[1],"fuseblk")
            self.assertIn("user_id=0",result[2])
            self.assertIn("group_id=0",result[2])

    def test_privileged_archiver_revalidates_explicit_ntfs_root_owned_output_exception(self):
        import os
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-ntfs-output-") as temp:
            base=Path(temp)
            output=base/"output"
            output.mkdir()
            requested_uid=os.getuid()+10000
            requested_gid=os.getgid()+10000
            archive=output/"archive.tar.zst"
            # Simulate the metadata semantics of a root-mapped NTFS/FUSE mount:
            # the directory is not owned by the requester, but mount policy has
            # already verified that this is a permitted NTFS output directory.
            with patch.object(privileged_archive,"root_owned_ntfs_output_directory",return_value=True):
                approved=privileged_archive.validate_output_path(
                    archive,requested_uid,requested_gid)
                fd=privileged_archive.create_output_file(
                    approved,requested_uid,requested_gid)
                os.close(fd)
                self.assertTrue(approved.is_file())
                privileged_archive.unlink_output_file(
                    approved,requested_uid,requested_gid)
            self.assertFalse(archive.exists())

    def test_privileged_archiver_rejects_output_directory_not_owned_by_requester(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-output-owner-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            alias=base/"root-owned-output"
            alias.symlink_to(Path("/tmp"),target_is_directory=True)
            archive=alias/"mm-redteam-must-not-exist.tar.zst"
            warnings=alias/"mm-redteam-must-not-exist-warnings.json"
            with self.assertRaisesRegex(RuntimeError,"not the requesting user|does not belong"):
                privileged_archive.create_archive(
                    stage,[],archive,warnings,os.getuid(),os.getgid(),"standard")
            self.assertFalse(Path("/tmp/mm-redteam-must-not-exist.tar.zst").exists())
            self.assertFalse(Path("/tmp/mm-redteam-must-not-exist-warnings.json").exists())

    def test_privileged_archiver_rejects_staging_directory_symlink(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-stage-symlink-") as temp:
            base=Path(temp)
            real_stage=base/"real-stage"
            (real_stage/"migration").mkdir(parents=True)
            stage_link=base/"stage-link"
            stage_link.symlink_to(real_stage,target_is_directory=True)
            output=base/"output"
            output.mkdir()
            archive=output/"archive.tar.zst"
            warnings=output/"warnings.json"
            with self.assertRaisesRegex(RuntimeError,"staging.*symbolic link"):
                privileged_archive.create_archive(
                    stage_link,[],archive,warnings,os.getuid(),os.getgid(),"standard")
            self.assertFalse(archive.exists())
            self.assertFalse(warnings.exists())

    def test_privileged_archiver_removes_partial_outputs_after_sigterm(self):
        import signal
        import sys
        import time
        with tempfile.TemporaryDirectory(prefix="mm-redteam-archive-sigterm-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            (stage/"migration"/"marker.txt").write_text("archive payload")
            archive=base/"mint-migration.tar.zst"
            warnings=base/"COPY_WARNINGS.json"
            code = chr(10).join([
                "import time, privileged_archive",
                "def slow_add(tf, source, arcname, warnings, stats):",
                "    time.sleep(30)",
                "privileged_archive.add_tree = slow_add",
                f"privileged_archive.create_archive({str(stage)!r}, [], {str(archive)!r}, {str(warnings)!r}, "
                "    __import__('os').getuid(), __import__('os').getgid(), 'standard')",
                ""
            ])
            proc=subprocess.Popen([sys.executable,"-c",code],
                                  cwd=str(Path(engine.__file__).parent),
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            deadline=time.time()+10
            while time.time()<deadline and not archive.exists():
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
            if not archive.exists():
                stdout,stderr=proc.communicate(timeout=2)
                self.fail("The subprocess did not enter archive creation. stdout="+stdout+" stderr="+stderr)
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
            proc.communicate()
            self.assertFalse(archive.exists(),
                             "SIGTERM left a partial TAR archive on the destination.")
            self.assertFalse(warnings.exists(),
                             "SIGTERM left an archive package without a valid warnings report.")

    def test_signal_immediately_after_output_open_is_deferred_until_cleanup_state_is_set(self):
        import signal
        import sys
        with tempfile.TemporaryDirectory(prefix="mm-redteam-signal-open-race-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"archive.tar.zst"
            warnings=base/"COPY_WARNINGS.json"
            code=chr(10).join([
                "import os,signal,privileged_archive",
                "real_create=privileged_archive.create_output_file",
                "def create_then_signal(*args,**kwargs):",
                "    fd=real_create(*args,**kwargs)",
                "    if args[0].name == 'archive.tar.zst': os.kill(os.getpid(),signal.SIGTERM)",
                "    return fd",
                "privileged_archive.create_output_file=create_then_signal",
                f"privileged_archive.create_archive({str(stage)!r},[],{str(archive)!r},{str(warnings)!r},os.getuid(),os.getgid(),'standard')",
                ""
            ])
            proc=subprocess.run(
                [sys.executable,"-c",code],
                cwd=str(Path(engine.__file__).parent),
                capture_output=True,text=True,timeout=20
            )
            self.assertNotEqual(proc.returncode,0)
            self.assertFalse(archive.exists(),
                             "A signal arriving just after O_EXCL creation left the archive behind.")
            self.assertFalse(warnings.exists())

    def test_privileged_archiver_cleans_partial_archive_if_compressor_cannot_start(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-archive-compressor-fail-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            archive=base/"mint-migration.tar.zst"
            warnings=base/"COPY_WARNINGS.json"
            with patch.object(privileged_archive.subprocess,"Popen",
                              side_effect=FileNotFoundError("synthetic missing zstd")):
                with self.assertRaisesRegex(FileNotFoundError,"missing zstd"):
                    privileged_archive.create_archive(
                        stage,[],archive,warnings,os.getuid(),os.getgid(),"standard")
            self.assertFalse(archive.exists(),"Partial TAR remained after compressor startup failure.")
            self.assertFalse(warnings.exists())

    def test_privileged_archiver_cleans_archive_if_warnings_file_cannot_be_created(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-archive-warnings-fail-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            (stage/"migration"/"marker.txt").write_text("archive payload")
            archive=base/"mint-migration.tar.zst"
            warnings=base/"COPY_WARNINGS.json"
            real_create=privileged_archive.create_output_file
            calls={"count":0}
            def fail_second_output(path,uid,gid):
                calls["count"]+=1
                if calls["count"]==2:
                    raise OSError("synthetic warnings write failure")
                return real_create(path,uid,gid)
            with patch.object(privileged_archive,"create_output_file",side_effect=fail_second_output):
                with self.assertRaisesRegex(OSError,"warnings write failure"):
                    privileged_archive.create_archive(
                        stage,[],archive,warnings,os.getuid(),os.getgid(),"standard")
            self.assertFalse(archive.exists(),"Archive remained without its required warnings file.")
            self.assertFalse(warnings.exists())

    def test_privileged_archiver_cleans_both_outputs_if_warning_rewrite_fails(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-archive-warning-rewrite-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            (stage/"migration"/"marker.txt").write_text("archive payload")
            archive=base/"mint-migration.tar.zst"
            warnings=base/"COPY_WARNINGS.json"
            with patch.object(privileged_archive,"chown_output_file",
                              side_effect=[OSError("first ownership warning"),
                                           RuntimeError("synthetic warning rewrite failure")]):
                with self.assertRaisesRegex(RuntimeError,"warning rewrite failure"):
                    privileged_archive.create_archive(
                        stage,[],archive,warnings,os.getuid(),os.getgid(),"standard")
            self.assertFalse(archive.exists())
            self.assertFalse(warnings.exists())

    def test_copy_warnings_report_missing_and_unreadable_roots_precisely(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-copy-warnings-") as temp:
            base=Path(temp)
            stage=base/"stage"
            payload=stage/"migration"
            payload.mkdir(parents=True)
            (payload/"manifest.txt").write_text("archive-payload")
            source=base/"source-data"
            source.mkdir()
            readable=source/"readable.txt"
            readable.write_text("keep-this")
            unreadable=source/"unreadable.txt"
            unreadable.write_text("cannot-read-this")
            unreadable.chmod(0)
            missing=base/"missing-after-scan"
            archive=base/"mint-migration.tar.zst"
            warnings_file=base/"COPY_WARNINGS.json"
            try:
                result=privileged_archive.create_archive(
                    stage,[source,missing],archive,warnings_file,
                    os.getuid(),os.getgid(),"standard")
            finally:
                unreadable.chmod(0o600)
            self.assertTrue(archive.is_file())
            self.assertTrue(warnings_file.is_file())
            self.assertGreaterEqual(result["warnings"],2)
            items=json.loads(warnings_file.read_text())
            by_path={item.get("path"):item.get("error","") for item in items}
            self.assertIn(str(missing),by_path)
            self.assertIn("missing",by_path[str(missing)].lower())
            self.assertIn(str(unreadable),by_path)
            self.assertTrue(by_path[str(unreadable)])
            listing=subprocess.run(
                ["tar","--zstd","-tf",str(archive)],
                capture_output=True,text=True,check=True
            ).stdout
            self.assertIn("migration/manifest.txt",listing)
            self.assertIn("source-data/readable.txt",listing)
            self.assertNotIn("source-data/unreadable.txt",listing)

    def test_archive_warning_count_matches_copy_warnings_payload(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-warning-count-") as temp:
            base=Path(temp)
            stage=base/"stage"
            payload=stage/"migration"
            payload.mkdir(parents=True)
            (payload/"marker.txt").write_text("marker")
            missing_one=base/"missing-one"
            missing_two=base/"missing-two"
            archive=base/"archive.tar.zst"
            warnings_file=base/"COPY_WARNINGS.json"
            result=privileged_archive.create_archive(
                stage,[missing_one,missing_two],archive,warnings_file,
                os.getuid(),os.getgid(),"standard")
            warnings=json.loads(warnings_file.read_text())
            self.assertEqual(result["warnings"],len(warnings))
            reported={item["path"] for item in warnings}
            self.assertEqual(reported,{str(missing_one),str(missing_two)})

    def test_privileged_archiver_refuses_archive_output_symlink(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-archive-output-symlink-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            protected=base/"protected-output.bin"
            protected.write_bytes(b"DO-NOT-OVERWRITE")
            dest=base/"destination"
            dest.mkdir()
            archive_link=dest/"mint-migration.tar.zst"
            archive_link.symlink_to(protected)
            warnings=dest/"warnings.json"
            with self.assertRaisesRegex((RuntimeError,OSError), "[Ss]ymbolic link|symlink"):
                privileged_archive.create_archive(
                    stage,[],archive_link,warnings,os.getuid(),os.getgid(),"standard")
            self.assertEqual(protected.read_bytes(),b"DO-NOT-OVERWRITE")

    def test_privileged_archiver_refuses_warnings_output_symlink(self):
        import privileged_archive
        with tempfile.TemporaryDirectory(prefix="mm-redteam-warnings-output-symlink-") as temp:
            base=Path(temp)
            stage=base/"stage"
            (stage/"migration").mkdir(parents=True)
            protected=base/"protected-warnings.txt"
            protected.write_text("DO-NOT-OVERWRITE")
            dest=base/"destination"
            dest.mkdir()
            archive=dest/"mint-migration.tar.zst"
            warnings_link=dest/"warnings.json"
            warnings_link.symlink_to(protected)
            with self.assertRaisesRegex((RuntimeError,OSError), "[Ss]ymbolic link|symlink"):
                privileged_archive.create_archive(
                    stage,[],archive,warnings_link,os.getuid(),os.getgid(),"standard")
            self.assertEqual(protected.read_text(),"DO-NOT-OVERWRITE")

    def test_privileged_helper_preserves_symlinks_without_following_external_targets(self):
        with tempfile.TemporaryDirectory(prefix="mm-redteam-symlink-archive-") as temp:
            base = Path(temp)
            outside = base / "outside"
            outside.mkdir()
            secret = outside / "secret.txt"
            secret.write_text("external-secret")
            source = base / "source"
            source.mkdir()
            (source / "link").symlink_to(outside, target_is_directory=True)
            stage = base / "stage"
            payload = stage / "migration"
            payload.mkdir(parents=True)
            archive = base / "archive.tar.zst"
            warnings = base / "warnings.json"

            with patch.object(engine, "command", return_value=(0, "", "")):
                result = __import__("privileged_archive").create_archive(
                    stage, [source], archive, warnings,
                    os.getuid(), os.getgid(), "standard"
                )
            self.assertGreaterEqual(result["files"], 0)
            listing = subprocess.run(
                ["zstd", "-dc", str(archive)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True
            )
            import tarfile as tfmod
            import io as iomod
            with tfmod.open(fileobj=iomod.BytesIO(listing.stdout), mode="r:") as tf:
                link = tf.getmember(str(source).lstrip("/") + "/link")
                self.assertTrue(link.issym())
                self.assertEqual(link.linkname, str(outside))


if __name__ == "__main__":
    unittest.main()
