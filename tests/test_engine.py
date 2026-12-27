import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import engine
import privileged_archive


class MigrationEngineTests(unittest.TestCase):
    def test_human_bytes(self):
        self.assertEqual(engine.human_bytes(0), "0.0 B")
        self.assertIn("KB", engine.human_bytes(1024))
        self.assertIn("GB", engine.human_bytes(1024**3))

    def test_backup_roots_are_data_only_and_exclude_separate_data_partition(self):
        roots = [Path(p) for p in engine.backup_roots({
            "docker_images":False,"vm_disks":False,"waydroid_data":False,
            "local_applications":False,
        })]
        resolved={p.resolve(strict=False) for p in roots}
        self.assertNotIn(Path.home().resolve(),resolved)
        for forbidden in ("/root","/etc","/opt","/usr/local",
                          "/var/lib/dpkg","/var/lib/flatpak","/var/lib/snapd",
                          "/var/cache/apt/archives","/var/lib/waydroid",
                          "/var/lib/libvirt/images","/mnt/data"):
            self.assertNotIn(Path(forbidden),roots)
        system_connection_roots = {Path("/etc/NetworkManager/system-connections"),
                                   Path("/etc/NetworkManager/NetworkManager.conf"),
                                   Path("/etc/wireguard"), Path("/etc/openvpn"), Path("/etc/ppp")}
        self.assertTrue(all(path.is_relative_to(Path.home()) or path in system_connection_roots
                            for path in roots))
        for path in system_connection_roots:
            if path.exists():
                self.assertIn(path,roots)

    def test_fat32_destination_is_rejected_before_backup_scan(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-fat32-") as temp:
            with patch.object(engine, "filesystem_type", return_value="vfat"), \
                 patch.object(engine, "backup_plan", side_effect=AssertionError("scan must not start")):
                with self.assertRaisesRegex(RuntimeError, "FAT32 destination not suitable"):
                    engine.create_backup(Path(temp))

    def test_package_is_not_encrypted(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-plan-") as temp:
            source = Path(temp) / "source"
            source.mkdir()
            (source / "sample.txt").write_text("test")
            with patch.object(engine, "backup_roots", return_value=[source]):
                plan = engine.backup_plan({"shared_partition": False})
        self.assertFalse(plan["encrypted"])
        self.assertIn("Unencrypted", plan["note"])

    def test_dpkg_inventory_is_populated(self):
        packages = engine.dpkg_inventory()
        self.assertGreater(len(packages), 100)
        self.assertIn("name", packages[0])
        self.assertIn("version", packages[0])
        self.assertIn("installed_size_bytes", packages[0])
        self.assertGreaterEqual(packages[0]["installed_size_bytes"], 0)

    def test_package_size_totals_handles_manual_subset_and_architectures(self):
        packages = [
            {"name": "libdemo:amd64", "installed_size_bytes": 1024},
            {"name": "libdemo:i386", "installed_size_bytes": 2048},
            {"name": "appdemo", "installed_size_bytes": 4096},
            {"name": "runtime", "installed_size_bytes": 8192},
        ]
        result = engine.package_size_totals(
            packages, ["libdemo", "appdemo", "not-installed"]
        )
        self.assertEqual(result["dpkg_installed_bytes"], 15360)
        self.assertEqual(result["apt_manual_installed_bytes"], 7168)

    def test_source_size_breakdown_is_additive_and_does_not_double_count_docker_volumes(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-size-breakdown-") as temp:
            base=Path(temp)
            home=base/"home"/"tester"
            system=base/"system"
            home.mkdir(parents=True)
            system.mkdir()
            stats={
                "files":5,"bytes":1500,
                "by_root":[
                    {"path":str(home),"files":2,"bytes":500},
                    {"path":str(system),"files":3,"bytes":1000},
                ],
            }
            docker={
                "images_count":2,"images_bytes":300,
                # Volume bytes are already in the filesystem roots above.
                "volumes_count":1,"volumes_bytes":700,
            }
            result=engine.source_size_breakdown(stats,docker,home=home)
        self.assertEqual(result["home_bytes"],500)
        self.assertEqual(result["other_bytes"],1000)
        self.assertEqual(result["docker_images_bytes"],300)
        self.assertEqual(result["total_bytes"],1800)
        self.assertEqual(result["total_files"],7)
        self.assertEqual(result["total_unreadable"],0)
        self.assertEqual(
            result["home_bytes"]+result["other_bytes"]+result["docker_images_bytes"],
            result["total_bytes"],
        )
        self.assertEqual(result["total_bytes"],1800)
        self.assertEqual(
            round(sum(float(result[key].split()[0]) for key in
                      ("home_human","other_human","docker_images_human")),3),
            float(result["total_human"].split()[0]),
        )
        self.assertEqual(result["total_human"].split()[1],
                         result["home_human"].split()[1])

    def test_source_size_breakdown_exposes_mutually_exclusive_export_categories(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-categories-") as temp:
            base=Path(temp)
            home=base/"home"/"tester"
            docker_root=base/"var"/"lib"/"docker"/"volumes"/"app"/"_data"
            home.mkdir(parents=True)
            docker_root.mkdir(parents=True)
            roots=[
                (home,2,200),(Path("/opt"),3,300),(Path("/etc"),4,400),
                (Path("/var/lib/libvirt/images"),5,500),
                (Path("/var/lib/waydroid"),6,600),(docker_root,7,700),
            ]
            stats={
                "files":27,"bytes":2700,"unreadable":0,
                "by_root":[
                    {"path":str(path),"files":count,"bytes":size,"unreadable":0}
                    for path,count,size in roots
                ],
            }
            docker={
                "images_count":2,"images_bytes":200,
                "volume_details":[{"name":"app","mountpoint":str(docker_root),"bytes":700}],
            }
            breakdown=engine.source_size_breakdown(stats,docker,home=home)
        by_key={item["key"]:item for item in breakdown["categories"]}
        self.assertEqual(
            set(by_key),
            {"home_files","applications","system","virtual_machines",
             "waydroid","docker_volumes","docker_images"},
        )
        expected={
            "home_files":200,"applications":300,"system":400,
            "virtual_machines":500,"waydroid":600,
            "docker_volumes":700,"docker_images":200,
        }
        self.assertEqual({key:item["bytes"] for key,item in by_key.items()},expected)
        self.assertEqual(sum(item["bytes"] for item in by_key.values()),breakdown["total_bytes"])
        self.assertEqual(sum(item["files"] for item in by_key.values()),breakdown["total_files"])
        self.assertEqual(
            round(sum(float(item["size_human"].split()[0]) for item in by_key.values()),1),
            round(float(breakdown["total_human"].split()[0]),1),
        )
        self.assertTrue(all(len(item["size_human"].split()[0].split(".")[-1]) == 1
                            for item in by_key.values()))
        for field in ("total_human","home_human","other_human","docker_images_human"):
            self.assertEqual(len(breakdown[field].split()[0].split(".")[-1]),1,field)


    def test_walk_inventory_builds_deterministic_weighted_sample_of_many_files(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-weighted-sample-") as temp:
            root=Path(temp)
            for index in range(100):
                (root/f"sample-{index:03d}.bin").write_bytes(bytes([index])* (32768+index*1024))
            (root/"tiny.txt").write_bytes(b"t"*(engine.COMPRESSION_SAMPLE_MIN_FILE_BYTES-1))
            first=[]
            second=[]
            groups=[]
            weights={}
            stats=engine.walk_inventory([root],sample_candidates=first,
                                        sample_groups=groups,sample_group_weights=weights)
            engine.walk_inventory([root],sample_candidates=second)
        # One root: the whole 64-candidate quota, deterministic (size, path) pairs.
        self.assertEqual(len(first),engine.COMPRESSION_SAMPLE_MAX_CANDIDATES)
        self.assertEqual(first,second)
        self.assertTrue(all(isinstance(item,tuple) and len(item)==2 for item in first))
        self.assertEqual(len({path for _size,path in first}),len(first))
        self.assertTrue(all(size>=engine.COMPRESSION_SAMPLE_MIN_FILE_BYTES for size,_path in first))
        names={Path(path).name for _size,path in first}
        self.assertGreater(len(names),32)
        self.assertNotIn("tiny.txt",names)
        # The two largest files are always kept, small ones come from the uniform draw.
        self.assertIn("sample-099.bin",names)
        self.assertIn("sample-098.bin",names)
        self.assertLess(min(size for size,_path in first),32768+40*1024)
        self.assertEqual(groups,[str(root)]*len(first))
        self.assertEqual(weights,{str(root):stats["bytes"]})

    def _two_root_sample_tree(self,base):
        small=base/"small-root"
        large=base/"large-root"
        small.mkdir()
        large.mkdir()
        for index in range(1000):
            (small/f"note-{index:04d}.txt").write_bytes(b"A"*4096)
        for index in range(3):
            (large/f"disk-{index}.img").write_bytes(b"B"*(4*1024*1024))
        return small,large

    def test_stratified_sample_keeps_a_root_of_few_large_files_next_to_many_small_files(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-strata-") as temp:
            small,large=self._two_root_sample_tree(Path(temp))
            candidates=[]; groups=[]; weights={}
            engine.walk_inventory([small,large],sample_candidates=candidates,
                                  sample_groups=groups,sample_group_weights=weights)
            report={}
            sample=engine.read_compression_sample(candidates,candidate_groups=groups,
                                                  group_weights=weights,report=report)
        self.assertLessEqual(len(candidates),engine.COMPRESSION_SAMPLE_MAX_CANDIDATES)
        self.assertEqual(len(groups),len(candidates))
        # Two roots: at most 32 candidates each; the 3 large files all survive.
        self.assertEqual(groups.count(str(small)),32)
        self.assertEqual(groups.count(str(large)),3)
        self.assertEqual(weights,{str(small):1000*4096,str(large):3*4*1024*1024})
        self.assertLessEqual(len(sample),engine.COMPRESSION_SAMPLE_LIMIT)
        small_bytes=sample.count(b"A")
        large_bytes=sample.count(b"B")
        self.assertEqual(small_bytes+large_bytes,len(sample))
        self.assertEqual(small_bytes,32*4096)
        self.assertEqual(large_bytes,3*4*1024*1024)
        # Volume-weighted: the large root weighs ~3x more and gets far more sample bytes.
        self.assertGreater(large_bytes*weights[str(small)],small_bytes*weights[str(large)])
        by_group={item["group"]:item for item in report["groups"]}
        self.assertEqual(report["groups_count"],2)
        self.assertEqual(by_group[str(small)]["sample_bytes"],small_bytes)
        self.assertEqual(by_group[str(large)]["sample_bytes"],large_bytes)
        self.assertEqual(report["sample_bytes"],len(sample))

    def test_stratified_sample_is_deterministic_with_non_overlapping_windows(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-strata-determinism-") as temp:
            base=Path(temp)
            small,large=self._two_root_sample_tree(base)
            payload=os.urandom(8*1024*1024)
            (large/"random.bin").write_bytes(payload)
            runs=[]
            for _attempt in range(2):
                candidates=[]; groups=[]; weights={}
                engine.walk_inventory([small,large],sample_candidates=candidates,
                                      sample_groups=groups,sample_group_weights=weights)
                kwargs=dict(limit=4*1024*1024,per_file=256*1024,
                            candidate_groups=groups,group_weights=weights)
                plan=engine.plan_compression_sample(candidates,**kwargs)
                sample=engine.read_compression_sample(candidates,**kwargs)
                runs.append((candidates,groups,plan,hashlib.sha256(sample).hexdigest(),len(sample)))
        self.assertEqual(runs[0],runs[1])
        _candidates,_groups,plan,_digest,sample_length=runs[0]
        self.assertEqual(sample_length,plan["planned_bytes"])
        self.assertLessEqual(sample_length,4*1024*1024)
        reads=[item for item in plan["reads"] if item["path"]==str(large/"random.bin")]
        # Several windows inside the large file, at distinct, non-overlapping offsets.
        self.assertGreater(len(reads),1)
        self.assertEqual(len({item["offset"] for item in reads}),len(reads))
        spans=sorted((item["offset"],item["offset"]+item["length"]) for item in reads)
        for (_start,end),(next_start,_next_end) in zip(spans,spans[1:]):
            self.assertLessEqual(end,next_start)
        self.assertTrue(all(0<=start and end<=len(payload) for start,end in spans))
        self.assertTrue(all(item["length"]<=256*1024 for item in reads))
        self.assertGreater(spans[-1][0],len(payload)//2)

    def test_stratified_sample_water_fills_budget_left_by_roots_without_capacity(self):
        mib=1024*1024
        with tempfile.TemporaryDirectory(prefix="mint-mm-strata-waterfill-") as temp:
            base=Path(temp)
            files={
                "heavy-a":(base/"heavy-a.txt",b"H"*(100*1024)),
                "heavy-b":(base/"heavy-b.txt",b"H"*(100*1024)),
                "light-1":(base/"light-1.bin",b"1"*(4*mib)),
                "light-3":(base/"light-3.bin",b"3"*(4*mib)),
            }
            for path,content in files.values():
                path.write_bytes(content)
            candidates=[(len(content),str(path)) for path,content in files.values()]
            groups=["heavy","heavy","light-1","light-3"]
            # The heavy root dominates by volume but its candidates are already read
            # entirely by the base budget: its share must flow to the light roots.
            weights={"heavy":1024*mib,"light-1":1*mib,"light-3":3*mib}
            report={}
            sample=engine.read_compression_sample(candidates,limit=4*mib,per_file=256*1024,
                                                  candidate_groups=groups,group_weights=weights,
                                                  report=report)
        self.assertEqual(len(sample),4*mib)
        self.assertEqual(sample.count(b"H"),200*1024)
        light_1_extra=sample.count(b"1")-256*1024
        light_3_extra=sample.count(b"3")-256*1024
        self.assertEqual(light_1_extra+light_3_extra,4*mib-200*1024-2*256*1024)
        self.assertAlmostEqual(light_3_extra/light_1_extra,3.0,places=3)
        self.assertEqual({item["group"]:item["sample_bytes"] for item in report["groups"]},
                         {"heavy":200*1024,"light-1":sample.count(b"1"),
                          "light-3":sample.count(b"3")})
        # Pure allocation helper: capped entries hand their excess to the others.
        self.assertEqual(engine._water_fill(10,[3,100,100],[1000,1,3]),[3,2,5])
        self.assertEqual(engine._water_fill(10,[0,4],[5,1]),[0,4])
        self.assertEqual(sum(engine._water_fill(7,[5,5,5],[1,1,1])),7)

    def test_source_size_breakdown_adds_docker_volume_when_mountpoint_was_unreadable(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-size-fallback-") as temp:
            base=Path(temp)
            home=base/"home"/"tester"
            volume=base/"var"/"lib"/"docker"/"volumes"/"open-webui"/"_data"
            home.mkdir(parents=True)
            volume.mkdir(parents=True)
            stats={
                "files":2,"bytes":1000,
                "by_root":[
                    {"path":str(home),"files":2,"bytes":1000,"unreadable":0},
                    {"path":str(volume),"files":0,"bytes":0,"unreadable":1},
                ],
            }
            docker={
                "images_count":2,"images_bytes":300,
                "volumes_count":1,"volumes_bytes":700,
                "volume_details":[
                    {"name":"open-webui","mountpoint":str(volume),"bytes":700}
                ],
            }
            result=engine.source_size_breakdown(stats,docker,home=home)
        self.assertEqual(result["home_bytes"],1000)
        self.assertEqual(result["other_bytes"],700)
        self.assertEqual(result["docker_volume_fallback_bytes"],700)
        self.assertEqual(result["docker_images_bytes"],300)
        self.assertEqual(result["total_bytes"],2000)
        self.assertEqual(result["other_unreadable"],1)
        self.assertEqual(result["total_unreadable"],1)

    def test_source_size_breakdown_does_not_add_docker_volume_already_inside_measured_parent(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-size-parent-") as temp:
            base=Path(temp)
            home=base/"home"/"tester"
            docker_root=base/"var"/"lib"/"docker"/"volumes"
            volume=docker_root/"open-webui"/"_data"
            home.mkdir(parents=True)
            volume.mkdir(parents=True)
            stats={
                "files":6,"bytes":1800,
                "by_root":[
                    {"path":str(home),"files":2,"bytes":500,"unreadable":0},
                    {"path":str(docker_root),"files":4,"bytes":1300,"unreadable":0},
                ],
            }
            docker={
                "images_count":0,"images_bytes":0,
                "volumes_count":1,"volumes_bytes":700,
                "volume_details":[
                    {"name":"open-webui","mountpoint":str(volume),"bytes":700}
                ],
            }
            result=engine.source_size_breakdown(stats,docker,home=home)
        self.assertEqual(result["other_bytes"],1300)
        self.assertEqual(result["docker_volume_fallback_bytes"],0)
        self.assertEqual(result["total_bytes"],1800)

    def test_directory_disk_usage_measures_existing_directories(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-dir-size-") as temp:
            base = Path(temp)
            first = base / "first"
            second = base / "second"
            first.mkdir()
            second.mkdir()
            (first / "a.bin").write_bytes(b"a" * 4096)
            (second / "b.bin").write_bytes(b"b" * 8192)
            size = engine.directory_disk_usage([first, second, base / "missing"])
            self.assertGreaterEqual(size, 12288)

    def test_allocated_file_bytes_deduplicates_links_and_counts_sparse_allocation(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-file-size-") as temp:
            base = Path(temp)
            source = base / "source.bin"
            source.write_bytes(b"x" * 8192)
            hardlink = base / "hardlink.bin"
            hardlink.hardlink_to(source)
            symlink = base / "symlink.bin"
            symlink.symlink_to(source)
            expected = source.stat().st_blocks * 512
            self.assertEqual(
                engine.allocated_file_bytes([source, hardlink, symlink]),
                expected
            )

    def test_compression_benchmark_returns_all_profiles(self):
        sample = (b"Migration benchmark sample " * 25000) + bytes(range(256)) * 100
        result = engine.benchmark_compression(sample)
        self.assertEqual(set(result), {"standard", "high", "very_high"})
        for item in result.values():
            self.assertGreater(item["throughput_bytes_second"], 0)
            self.assertGreater(item["ratio"], 0)
        self.assertEqual(result["standard"]["codec"], "zstd")
        self.assertEqual(result["high"]["codec"], "xz")
        self.assertEqual(result["very_high"]["level"], "9e")
        self.assertEqual(result["standard"]["workers"], 4)
        self.assertEqual(result["high"]["workers"], 4)
        self.assertEqual(result["very_high"]["workers"], 1)

    def test_docker_size_parser(self):
        self.assertEqual(engine.parse_docker_size("6.46GB"), 6460000000)
        self.assertEqual(engine.parse_docker_size("1.118GB"), 1118000000)
        self.assertEqual(engine.parse_docker_size("512MiB"), 512 * 1024 * 1024)
        self.assertEqual(engine.parse_docker_size("unknown"), 0)

    def test_docker_payload_estimate_prefers_unique_image_sizes_and_inspects_volume_mountpoints(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-docker-estimate-") as temp:
            mountpoint=Path(temp)/"open-webui"
            mountpoint.mkdir()
            image_listing="id-one|6.46GB\nid-two|6.51GB\n"
            docker_df=(
                "Images space usage:\n"
                "REPOSITORY TAG IMAGE ID CREATED SIZE SHARED SIZE UNIQUE SIZE CONTAINERS\n"
                "openwebui/open-webui 0.13.5 id-one 13 days ago 6.46GB 0B 6.464GB 1\n"
                "ghcr.io/open-webui/open-webui main id-two 2 months ago 6.51GB 0B 6.505GB 1\n"
                "Containers space usage:\n"
                "Local Volumes space usage:\n"
                "VOLUME NAME LINKS SIZE\n"
                "open-webui 2 1.118GB\n"
                "Build cache usage: 0B\n"
            )
            inspected=json.dumps([{"Name":"open-webui","Mountpoint":str(mountpoint)}])
            with patch.object(engine.shutil,"which",return_value="/usr/bin/docker"):
                with patch.object(engine,"command",side_effect=[
                    (0,image_listing,""),(0,docker_df,""),(0,"open-webui",""),(0,inspected,"")
                ]):
                    result=engine.docker_payload_estimate({"docker_images":True})
        self.assertEqual(result["images_count"],2)
        self.assertEqual(result["images_bytes"],
                         engine.parse_docker_size("6.464GB")+engine.parse_docker_size("6.505GB"))
        self.assertEqual(result["volumes_count"],1)
        self.assertEqual(result["volumes_bytes"],engine.parse_docker_size("1.118GB"))
        self.assertEqual(result["volume_details"][0]["mountpoint"],str(mountpoint))

    def test_privileged_archiver_supports_zstd_and_xz(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-codecs-") as temp:
            base = Path(temp)
            stage = base / "stage"
            payload = stage / "migration"
            payload.mkdir(parents=True)
            (payload / "manifest.txt").write_text("plaintext migration test")
            source = base / "source"
            source.mkdir()
            (source / "data.bin").write_bytes(bytes(range(256)) * 2048)
            for profile, suffix, command in (
                ("standard", ".tar.zst", ["tar", "--zstd", "-tf"]),
                ("high", ".tar.xz", ["tar", "-Jtf"]),
                ("very_high", ".tar.xz", ["tar", "-Jtf"]),
            ):
                archive = base / f"{profile}{suffix}"
                warnings = base / f"{profile}-warnings.json"
                privileged_archive.create_archive(
                    stage, [source], archive, warnings,
                    os.getuid(), os.getgid(), profile
                )
                self.assertTrue(archive.is_file())
                checked = subprocess.run(command + [str(archive)], capture_output=True, text=True)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertIn("migration/manifest.txt", checked.stdout)
                self.assertIn("data.bin", checked.stdout)
                copy_warnings = json.loads(warnings.read_text(encoding="utf-8"))
                self.assertEqual(copy_warnings, [], "A clean test archive must not invent ownership warnings.")

    def test_dummy_backup_is_plaintext_and_self_contained(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-test-") as temp:
            base = Path(temp)
            source = base / "source"
            destination = base / "usb"
            source.mkdir()
            destination.mkdir()
            (source / ".ssh").mkdir()
            (source / ".ssh/id_ed25519").write_text("TEST PRIVATE KEY - DUMMY")
            (source / ".mozilla/profile").mkdir(parents=True)
            (source / ".mozilla/profile/cookies.sqlite").write_text("DUMMY COOKIES")
            (source / ".env").write_text("TEST_SECRET=dummy")
            (source / ".config/gh").mkdir(parents=True)
            (source / ".config/gh/hosts.yml").write_text("github.com: oauth_token: dummy")
            (source / ".cache").mkdir()
            (source / ".cache/tmp").write_text("regenerable")
            migration = {"warnings": []}

            def write_dummy_metadata(stage, report):
                folder = stage / "migration"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "manifest.json").write_text('{"test": true}')
                (folder / "data-roots.json").write_text("[]")
                (folder / "source-home-relative.txt").write_text("home/source-user\\n")
                (folder / "restore.sh").write_text(engine.remote_only_restore_script())
                (folder / "restore.sh").chmod(0o755)
                catalog = engine.restore_catalog.build_restore_catalog(report)
                (folder / "RESTORE-CATALOG.json").write_text(json.dumps(catalog))
                (folder / "RESTORE-CATALOG.md").write_text(
                    engine.restore_catalog.catalog_markdown(catalog))

            def fake_privileged_archive(stage, roots, archive, warnings_path, callback=None,
                                        total_files=1, compression="standard"):
                return privileged_archive.create_archive(
                    stage, roots, archive, warnings_path, os.getuid(), os.getgid(), compression,
                    home=source,
                )

            with patch.object(engine, "backup_roots", return_value=[source]), \
                 patch.object(engine, "scan_system", return_value=migration), \
                 patch.object(engine, "write_metadata", side_effect=write_dummy_metadata), \
                 patch.object(engine, "export_docker", return_value={
                     "images_saved": 0, "volumes_exported": 0,
                     "volumes_inventoried": 0, "warnings": []
                 }), \
                 patch.object(engine, "start_privileged_archive_session", return_value=None), \
                 patch.object(engine, "create_archive_as_root", side_effect=fake_privileged_archive):
                result = engine.create_backup(destination, {"compression_profile": "high"})

            archive = Path(result["archive"])
            self.assertTrue(archive.exists())
            self.assertFalse(result["encrypted"])
            self.assertEqual(archive.name, "mint-migration.tar.xz")
            package_dir = Path(result["directory"])
            info_dir = package_dir / "RESTORE-INFO"
            self.assertTrue((package_dir / "RESTORE.sh").exists())
            self.assertTrue((info_dir / "SHA256SUMS.txt").exists())
            self.assertEqual(
                {item.name for item in package_dir.iterdir()},
                {"RESTORE.sh", "RESTORE-INFO", archive.name}
            )
            menu = (package_dir / "RESTORE.sh").read_text()
            self.assertNotIn("RESTORE-GUIDED.sh", menu)
            self.assertIn("RESTORE-CHATGPT.sh", menu)
            self.assertIn("Reconstruction with ChatGPT and Remote Desktop Commander", menu)
            self.assertIn("zenity --list --radiolist", menu)
            self.assertFalse((info_dir / "RESTORE-GUIDED.sh").exists())
            chatgpt_launcher = (info_dir / "RESTORE-CHATGPT.sh").read_text()
            # The agent script is written into the extraction; no download goes into a shell.
            self.assertIn("START-DESKTOP-COMMANDER.sh", chatgpt_launcher)
            self.assertNotIn("remote-linux.sh", chatgpt_launcher)
            self.assertNotIn("sudo tar", chatgpt_launcher)
            self.assertIn("--no-same-owner", chatgpt_launcher)
            source = json.loads((info_dir / "DESKTOP-COMMANDER-SOURCE.json").read_text())
            self.assertEqual(set(source), {"desktop_commander_version", "desktop_commander_found_in",
                                           "node_version", "node_minimum"})
            self.assertTrue((info_dir / "CHATGPT-RESTORE-PROMPT.md").is_file())
            self.assertTrue((info_dir / "RESTORE-GUIDE.md").is_file())
            self.assertTrue((info_dir / "RESTORE-PREFLIGHT.py").is_file())
            self.assertTrue((info_dir / "RESTORE-CATALOG.json").is_file())
            self.assertTrue((info_dir / "DESKTOP-COMMANDER-SETUP-PROMPT.md").is_file())
            digest = subprocess.run(["sha256sum", "--strict", "-c", "SHA256SUMS.txt"],
                                    cwd=info_dir, capture_output=True, text=True)
            self.assertEqual(digest.returncode, 0, digest.stderr)
            listing = subprocess.run(["tar", "-Jtf", str(archive)],
                                     capture_output=True, text=True)
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertTrue(any(".ssh/id_ed25519" in x for x in listing.stdout.splitlines()))
            self.assertTrue(any(".config/gh/hosts.yml" in x for x in listing.stdout.splitlines()))
            self.assertTrue(any(".mozilla/profile/cookies.sqlite" in x for x in listing.stdout.splitlines()))
            self.assertTrue(any(".env" in x for x in listing.stdout.splitlines()))
            self.assertFalse(any(".cache/" in x for x in listing.stdout.splitlines()))


    def _run_synthetic_backup(self, destination, fail_late=False, fail_integrity=False):
        source = destination.parent / "synthetic-source"
        source.mkdir()
        (source / "payload.txt").write_text("synthetic backup payload")
        migration = {"warnings": []}

        def write_dummy_metadata(stage, report):
            folder = stage / "migration"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "manifest.json").write_text('{"test": true}')
            (folder / "data-roots.json").write_text("[]")
            (folder / "source-home-relative.txt").write_text("home/source-user\\n")
            (folder / "restore.sh").write_text(engine.remote_only_restore_script())
            (folder / "restore.sh").chmod(0o755)
            catalog = engine.restore_catalog.build_restore_catalog(report)
            (folder / "RESTORE-CATALOG.json").write_text(json.dumps(catalog))
            (folder / "RESTORE-CATALOG.md").write_text(engine.restore_catalog.catalog_markdown(catalog))

        def fake_privileged_archive(stage, roots, archive, warnings_path, callback=None,
                                    total_files=1, compression="standard"):
            self.assertTrue(archive.name.endswith(".partial"))
            return privileged_archive.create_archive(
                stage, roots, archive, warnings_path, os.getuid(), os.getgid(), compression
            )

        real_run = engine.BackupControl.run

        def run_with_integrity_failure(control, args, **options):
            if fail_integrity:
                return 1, "", "forced validation failure"
            return real_run(control, args, **options)

        with patch.object(engine, "backup_roots", return_value=[source]), \
             patch.object(engine, "scan_system", return_value=migration), \
             patch.object(engine, "write_metadata", side_effect=write_dummy_metadata), \
             patch.object(engine, "export_docker", return_value={
                 "images_saved": 0, "volumes_exported": 0,
                 "volumes_inventoried": 0, "warnings": []
             }), \
             patch.object(engine, "start_privileged_archive_session", return_value=None), \
             patch.object(engine, "create_archive_as_root", side_effect=fake_privileged_archive), \
             patch.object(engine.BackupControl, "run", new=run_with_integrity_failure), \
             patch.object(engine.restore_package_tools, "package_checksums",
                          side_effect=RuntimeError("forced late package finalization failure")
                          if fail_late else None):
            return engine.create_backup(destination, {"compression_profile": "high"})

    def test_compression_sample_reads_sparse_file_data_extents_not_holes(self):
        if not hasattr(os, "SEEK_DATA") or not hasattr(os, "SEEK_HOLE"):
            self.skipTest("SEEK_DATA/SEEK_HOLE not available")
        with tempfile.TemporaryDirectory(prefix="mint-mm-sparse-sample-") as temp:
            path = Path(temp) / "sparse.img"
            logical_size = 128 * 1024 * 1024
            first = b"A" * 4096
            second = b"B" * 8192
            with path.open("wb") as stream:
                stream.write(first)
                stream.seek(32 * 1024 * 1024)
                stream.write(second)
                stream.truncate(logical_size)
            spans = privileged_archive.sparse_extents(path)
            if spans is None:
                self.skipTest("The file system does not describe the holes")
            expected = sum(length for _offset, length in spans[1])
            if expected <= 0 or expected >= logical_size * 0.90:
                self.skipTest("The file system does not create a usable sparse file")
            report = {}
            sample = engine.read_compression_sample(
                [(logical_size, str(path))], limit=1024 * 1024,
                per_file=256 * 1024, report=report,
            )
        self.assertEqual(len(sample), expected)
        self.assertEqual(report["sparse_candidates"], 1)
        self.assertNotIn(0, sample, "The holes of the sparse file must not dilute the sample.")
        self.assertEqual(sample.count(ord("A")) + sample.count(ord("B")), len(sample))


    def test_verified_archive_is_atomically_published_and_preserved_on_late_failure(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-preserve-verified-") as temp:
            base = Path(temp)
            destination = base / "usb"
            destination.mkdir()
            with self.assertRaisesRegex(RuntimeError, "forced late package finalization failure"):
                self._run_synthetic_backup(destination, fail_late=True)

            packages = list(destination.glob("Mint-Migration-*"))
            self.assertEqual(len(packages), 1)
            package = packages[0]
            archive = package / "mint-migration.tar.xz"
            self.assertTrue(archive.is_file())
            self.assertFalse((package / (archive.name + ".partial")).exists())
            self.assertTrue((package / "INCOMPLETE.txt").is_file())
            self.assertIn("DO NOT RESTORE", (package / "INCOMPLETE.txt").read_text())
            info = package / "RESTORE-INFO"
            self.assertTrue(info.is_dir())
            self.assertFalse((info / "SHA256SUMS.txt").exists())
            self.assertTrue((info / "manifest-summary.json").is_file())
            summary = json.loads((info / "manifest-summary.json").read_text())
            self.assertIs(summary["verified"], False)
            self.assertIs(summary["complete"], False)
            self.assertEqual(summary["status"], "incomplete")
            self.assertIn("forced late package finalization failure", summary["incomplete_reason"])
            checked = subprocess.run(
                ["tar", "-Jtf", str(archive)], capture_output=True, text=True
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_archive_integrity_failure_deletes_partial_and_unpublished_package(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-delete-partial-") as temp:
            base = Path(temp)
            destination = base / "usb"
            destination.mkdir()
            with self.assertRaisesRegex(RuntimeError, "Archive unreadable"):
                self._run_synthetic_backup(destination, fail_integrity=True)
            self.assertEqual(list(destination.glob("Mint-Migration-*")), [])
            self.assertEqual(list(destination.glob("*.partial")), [])


    def test_compression_sample_uses_multiple_windows_of_large_files(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-multi-window-") as temp:
            source=Path(temp)/"large.bin"
            source.write_bytes((b"0123456789abcdef"*65536))
            source_size=source.stat().st_size
            sample=engine.read_compression_sample([(source_size,str(source))])
        self.assertEqual(len(sample),source_size)
        self.assertGreater(len(sample),128*1024)

    def test_walk_inventory_skips_permission_denied_root_and_continues(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-denied-root-") as temp:
            base = Path(temp)
            accessible = base / "accessible"
            blocked = base / "docker-volume" / "_data"
            accessible.mkdir()
            (accessible / "kept.txt").write_text("visible")
            original_exists = Path.exists

            def guarded_exists(path):
                if path == blocked:
                    raise PermissionError(13, "Permission denied", str(blocked))
                return original_exists(path)

            with patch.object(Path, "exists", new=guarded_exists):
                result = engine.walk_inventory([accessible, blocked])

            self.assertEqual(result["files"], 1)
            self.assertEqual(result["unreadable"], 1)
            self.assertEqual(result["by_root"][0]["files"], 1)
            self.assertEqual(result["by_root"][1]["path"], str(blocked))
            self.assertEqual(result["by_root"][1]["unreadable"], 1)
            self.assertIn("Permission denied", result["by_root"][1]["error"])

    def test_walk_inventory_counts_hardlink_bytes_once_within_one_root(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-hardlink-intra-") as temp:
            root = Path(temp) / "root"
            (root / "sub").mkdir(parents=True)
            source = root / "data.bin"
            source.write_bytes(os.urandom(5000))
            (root / "sub" / "alias.bin").hardlink_to(source)
            result = engine.walk_inventory([root])
        self.assertEqual(result["files"], 2)
        self.assertEqual(result["bytes"], 5000)
        self.assertEqual(result["by_root"][0]["files"], 2)
        self.assertEqual(result["by_root"][0]["bytes"], 5000)

    def test_walk_inventory_counts_hardlink_bytes_once_across_roots(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-hardlink-inter-") as temp:
            base = Path(temp)
            first = base / "first"
            second = base / "second"
            first.mkdir()
            second.mkdir()
            source = first / "data.bin"
            source.write_bytes(os.urandom(7000))
            alias = second / "alias.bin"
            alias.hardlink_to(source)
            cases = {
                "directory roots": [first, second],
                "directory then file root": [first, alias],
                "file root then directory": [alias, first],
            }
            for case, roots in cases.items():
                with self.subTest(case):
                    result = engine.walk_inventory(roots)
                    self.assertEqual(result["files"], 2)
                    self.assertEqual(result["bytes"], 7000)
                    self.assertEqual([item["files"] for item in result["by_root"]], [1, 1])
                    self.assertEqual([item["bytes"] for item in result["by_root"]], [7000, 0])

    def test_walk_inventory_counts_unrelated_regular_files_separately(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-unrelated-") as temp:
            root = Path(temp)
            payload = os.urandom(3000)
            # Identical content but distinct inodes: both must be counted.
            (root / "a.bin").write_bytes(payload)
            (root / "b.bin").write_bytes(payload)
            (root / "c.bin").write_bytes(os.urandom(7000))
            result = engine.walk_inventory([root])
        self.assertEqual(result["files"], 3)
        self.assertEqual(result["bytes"], 13000)
        self.assertEqual(result["by_root"][0]["bytes"], 13000)

    def test_walk_inventory_counts_sparse_file_by_physical_allocation(self):
        if not hasattr(os, "SEEK_DATA") or not hasattr(os, "SEEK_HOLE"):
            self.skipTest("SEEK_DATA/SEEK_HOLE not available")
        with tempfile.TemporaryDirectory(prefix="mint-mm-sparse-inventory-") as temp:
            root = Path(temp)
            sparse = root / "disk.img"
            logical_size = 64 * 1024 * 1024
            with sparse.open("wb") as stream:
                stream.write(os.urandom(4096))
                stream.truncate(logical_size)
            st = sparse.stat()
            allocated = st.st_blocks * 512
            if (allocated >= st.st_size * 0.5
                    or privileged_archive.sparse_extents(sparse) is None):
                self.skipTest("The temporary file system does not create detectable holes")
            (root / "sparse-alias.img").hardlink_to(sparse)
            with patch("builtins.open", side_effect=AssertionError("content read")), \
                 patch("os.read", side_effect=AssertionError("content read")):
                result = engine.walk_inventory([root])
        self.assertEqual(st.st_size, logical_size)
        self.assertEqual(result["files"], 2)
        self.assertEqual(result["bytes"], allocated)
        self.assertLess(result["bytes"], logical_size)


    # --- VM disks in a root-only directory: stat() metadata fallback ---------

    FAKE_BENCHMARK = {
        key: {"ratio": 0.5, "throughput_bytes_second": 1000, "throughput_human": "1.0 KB/s",
              "codec": "zstd", "level": "3", "label": key}
        for key in ("standard", "high", "very_high")
    }

    @staticmethod
    def _make_sparse_disk(path, logical_size=64 * 1024 * 1024):
        with path.open("wb") as stream:
            stream.write(os.urandom(4096))
            stream.truncate(logical_size)
        return path.stat()

    def _lock_listing(self, directory, mode=0o111):
        """Make a directory traversable but not listable, like root-only 0711."""
        def unlock():
            try:
                directory.chmod(0o700)
            except FileNotFoundError:
                pass
        directory.chmod(mode)
        # Fallback if an assertion fails first; tests unlock before cleanup.
        self.addCleanup(unlock)
        try:
            os.listdir(directory)
        except PermissionError:
            return unlock
        self.skipTest("Permissions not applied (run as root?)")

    def _plan_with_vm_disks(self, roots, disk_paths):
        vm_meta = {"available": True, "guests": ["qa-vm"], "pools": [], "storage": [],
                   "domain_xml": [], "pool_xml": [], "warnings": [],
                   "disk_files": [{"guest": "qa-vm", "path": str(p)} for p in disk_paths]}
        with patch.object(engine, "vm_inventory", return_value=vm_meta), \
             patch.object(engine, "benchmark_compression", return_value=self.FAKE_BENCHMARK):
            return engine.backup_plan(
                {"docker_images":False,"vm_disks":True},
                roots=roots,
                benchmark_compression_estimate=True,
            )

    def test_vm_disk_in_unlistable_root_falls_back_to_physical_allocation(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-vm-fallback-") as temp:
            images = Path(temp) / "images"
            images.mkdir()
            disk = images / "qa-vm.qcow2"
            st = self._make_sparse_disk(disk)
            allocated = st.st_blocks * 512
            if allocated >= st.st_size * 0.90:
                self.skipTest("The temporary file system does not create a sparse file")
            unlock = self._lock_listing(images)

            stats = engine.walk_inventory([images], known_file_paths=[str(disk)])
            self.assertEqual(stats["known_file_paths_scanned"], [])
            self.assertEqual(stats["bytes"], 0)
            self.assertGreaterEqual(stats["unreadable"], 1)
            json.dumps(stats)
            with patch("builtins.open", side_effect=AssertionError("content read")), \
                 patch("os.open", side_effect=AssertionError("file opened")), \
                 patch("os.read", side_effect=AssertionError("content read")):
                fallback = engine.known_file_metadata_fallback(
                    [str(disk)], stats["known_file_paths_scanned"])
            self.assertEqual(fallback["bytes"], allocated)
            self.assertEqual(fallback["files"], 1)
            self.assertEqual(fallback["unknown_files"], 0)

            plan = self._plan_with_vm_disks([images], [disk])
            unlock()
        self.assertEqual(plan["vm_metadata_fallback_bytes"], allocated)
        self.assertEqual(plan["vm_metadata_fallback_files"], 1)
        self.assertEqual(plan["vm_metadata_unknown_files"], 0)
        self.assertEqual(plan["unobserved_bytes"], allocated)
        self.assertEqual(plan["bytes"], allocated)
        self.assertEqual(plan["files"], 1)
        breakdown = plan["size_breakdown"]
        for key in ("vm_metadata_fallback_bytes", "unobserved_bytes"):
            self.assertEqual(breakdown[key], allocated)
        self.assertEqual(breakdown["vm_metadata_fallback_files"], 1)
        self.assertEqual(breakdown["total_bytes"], allocated)
        vm_category = next(c for c in breakdown["categories"] if c["key"] == "virtual_machines")
        self.assertEqual((vm_category["files"], vm_category["bytes"]), (1, allocated))
        self.assertEqual(sum(c["bytes"] for c in breakdown["categories"]), breakdown["total_bytes"])
        standard = plan["compression_estimates"]["standard"]
        self.assertEqual(standard["unobserved_bytes"], allocated)
        self.assertEqual(standard["archive_bytes"],
                         int(allocated * 1.0 + 1 * 256 * 0.22 + 16 * 1024 * 1024))
        self.assertTrue(any("cannot be listed" in w for w in plan["warnings"]))
        json.dumps(plan)

    def test_vm_disk_already_scanned_is_not_counted_twice(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-vm-scanned-") as temp:
            images = Path(temp) / "images"
            images.mkdir()
            disk = images / "qa-vm.raw"
            disk.write_bytes(os.urandom(5000))
            stats = engine.walk_inventory([images], known_file_paths=[str(disk)])
            self.assertEqual(stats["known_file_paths_scanned"], [str(disk)])
            fallback = engine.known_file_metadata_fallback(
                [str(disk)], stats["known_file_paths_scanned"])
            self.assertEqual((fallback["bytes"], fallback["files"], fallback["unknown_files"]),
                             (0, 0, 0))
            plan = self._plan_with_vm_disks([images], [disk])
        self.assertEqual(plan["bytes"], 5000)
        self.assertEqual(plan["files"], 1)
        self.assertEqual(plan["vm_metadata_fallback_bytes"], 0)
        self.assertEqual(plan["unobserved_bytes"], 0)
        self.assertEqual(plan["size_breakdown"]["total_bytes"], 5000)
        self.assertFalse(plan["compression_estimates"]["standard"]["throughput_uncertain"])

    def test_vm_disk_paths_sharing_one_inode_fall_back_once(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-vm-hardlink-") as temp:
            images = Path(temp) / "images"
            images.mkdir()
            disk = images / "qa-vm.qcow2"
            st = self._make_sparse_disk(disk)
            alias = images / "qa-vm-alias.qcow2"
            alias.hardlink_to(disk)
            allocated = st.st_blocks * 512
            if allocated >= st.st_size * 0.90:
                self.skipTest("The temporary file system does not create a sparse file")
            unlock = self._lock_listing(images)
            fallback = engine.known_file_metadata_fallback([str(disk), str(alias)], [])
            self.assertEqual(fallback["files"], 1)
            self.assertEqual(fallback["bytes"], allocated)
            plan = self._plan_with_vm_disks([images], [disk, alias])
            unlock()
        self.assertEqual(plan["vm_metadata_fallback_files"], 1)
        self.assertEqual(plan["vm_metadata_fallback_bytes"], allocated)
        self.assertEqual(plan["bytes"], allocated)

    def test_vm_disk_without_metadata_is_reported_unknown_not_zero(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-vm-unknown-") as temp:
            images = Path(temp) / "images"
            images.mkdir()
            disk = images / "qa-vm.qcow2"
            disk.write_bytes(os.urandom(5000))
            unlock = self._lock_listing(images, mode=0o000)
            try:
                disk.stat()
            except PermissionError:
                pass
            else:
                self.skipTest("stat() remains possible (run as root?)")
            fallback = engine.known_file_metadata_fallback([str(disk)], [])
            self.assertEqual(fallback["unknown_files"], 1)
            self.assertEqual(fallback["unknown_paths"], [str(disk)])
            self.assertEqual((fallback["files"], fallback["bytes"]), (0, 0))
            plan = self._plan_with_vm_disks([images], [disk])
            unlock()
        self.assertEqual(plan["vm_metadata_unknown_files"], 1)
        self.assertEqual(plan["size_breakdown"]["vm_metadata_unknown_files"], 1)
        self.assertEqual(plan["vm_metadata_fallback_files"], 0)
        self.assertEqual(plan["unobserved_bytes"], 0)
        self.assertGreaterEqual(plan["unreadable"], 1)
        self.assertTrue(any("unknown size" in w for w in plan["warnings"]))

    def test_vm_disk_outside_archive_roots_gets_no_fallback(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-vm-outside-") as temp:
            source = Path(temp) / "source"
            source.mkdir()
            (source / "kept.txt").write_text("x")
            outside = Path(temp) / "elsewhere.qcow2"
            outside.write_bytes(os.urandom(5000))
            plan = self._plan_with_vm_disks([source], [outside])
        self.assertEqual(plan["vm_metadata_fallback_files"], 0)
        self.assertEqual(plan["vm_metadata_unknown_files"], 0)
        self.assertEqual(plan["bytes"], 1)

    def test_estimate_compression_keeps_unobserved_bytes_uncompressed(self):
        visible = 10000
        stats = {"bytes": visible + 4096, "files": 0, "directories": 0, "unobserved_bytes": 4096}
        result = engine.estimate_compression(stats, self.FAKE_BENCHMARK, 0)
        for key, estimate in result.items():
            with self.subTest(key):
                self.assertEqual(estimate["archive_bytes"],
                                 int(visible * 0.5 + 4096 * 1.0 + 16 * 1024 * 1024))
                self.assertEqual(estimate["unobserved_bytes"], 4096)
                self.assertEqual(estimate["observed_bytes"], visible)
                self.assertEqual(estimate["unobserved_ratio"], 1.0)
                self.assertIn("ratio 1.0", estimate["unobserved_assumption"])
                self.assertTrue(estimate["throughput_uncertain"])
                self.assertTrue(estimate["duration_note"])
                self.assertEqual(estimate["estimated_seconds"], round((visible + 4096) / 1000))
                self.assertEqual(estimate["ratio"], 0.5)
        legacy = engine.estimate_compression(
            {"bytes": visible + 4096, "files": 0, "directories": 0}, self.FAKE_BENCHMARK, 0)
        self.assertEqual(legacy["standard"]["archive_bytes"],
                         int((visible + 4096) * 0.5 + 16 * 1024 * 1024))
        self.assertEqual(legacy["standard"]["unobserved_bytes"], 0)
        self.assertFalse(legacy["standard"]["throughput_uncertain"])

    def test_unreadable_docker_volume_and_vm_fallback_are_both_uncompressed(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-docker-unobserved-") as temp:
            source = Path(temp) / "source"
            source.mkdir()
            (source / "visible.bin").write_bytes(b"v" * 10000)
            vm_disk = source / "vm" / "qa-vm.qcow2"
            missing_volume = Path(temp) / "docker" / "volumes" / "db" / "_data"
            vm_meta = {"available": True, "guests": ["qa-vm"], "pools": [], "storage": [],
                       "domain_xml": [], "pool_xml": [], "warnings": [],
                       "disk_files": [{"guest": "qa-vm", "path": str(vm_disk)}]}
            vm_fallback = {"bytes": 4096, "files": 1, "unknown_files": 0,
                           "paths": [str(vm_disk)], "unknown_paths": []}
            docker = {"images_bytes": 0, "images_count": 0, "volumes_count": 1,
                      "volumes_bytes": 7000, "volume_details": [
                          {"name": "db", "mountpoint": str(missing_volume), "bytes": 7000}],
                      "bind_details": []}
            with patch.object(engine, "vm_inventory", return_value=vm_meta), \
                 patch.object(engine, "known_file_metadata_fallback", return_value=vm_fallback), \
                 patch.object(engine, "docker_payload_estimate", return_value=docker), \
                 patch.object(engine, "benchmark_compression", return_value=self.FAKE_BENCHMARK):
                plan = engine.backup_plan(
                    {"docker_images":False},
                    roots=[source],
                    benchmark_compression_estimate=True,
                )
        unobserved = 4096 + 7000
        breakdown = plan["size_breakdown"]
        self.assertEqual(breakdown["docker_volume_fallback_bytes"], 7000)
        self.assertEqual(breakdown["filesystem_bytes"], 10000 + unobserved)
        self.assertEqual(plan["unobserved_bytes"], unobserved)
        self.assertEqual(plan["unobserved_vm_bytes"], 4096)
        self.assertEqual(plan["unobserved_docker_volume_bytes"], 7000)
        self.assertEqual(breakdown["unobserved_bytes"], unobserved)
        sample_meta = plan["docker_estimate"]["compression_sample"]
        self.assertEqual(sample_meta["strategy"], "root_stratified_volume_weighted")
        self.assertEqual(sample_meta["groups"], 1)
        self.assertEqual(sample_meta["files"], 1)
        self.assertEqual(sample_meta["bytes"], 10000)
        self.assertEqual(sample_meta["unobserved_bytes"], unobserved)
        self.assertNotIn("112", sample_meta["method"])
        for key, estimate in plan["compression_estimates"].items():
            with self.subTest(key):
                self.assertEqual(estimate["unobserved_bytes"], unobserved)
                self.assertEqual(estimate["observed_bytes"], 10000)
                self.assertEqual(estimate["unobserved_ratio"], 1.0)
                self.assertEqual(estimate["archive_bytes"], int(
                    10000 * 0.5 + unobserved * 1.0
                    + (plan["files"] + plan["directories"]) * 256 * 0.22
                    + 16 * 1024 * 1024))
        self.assertTrue(any("Docker volumes unreadable" in w for w in plan["warnings"]))
        json.dumps(plan)


if __name__ == "__main__":
    unittest.main()
