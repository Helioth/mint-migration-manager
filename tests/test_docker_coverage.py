import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine


class DockerMigrationCoverageTests(unittest.TestCase):
    def test_docker_checkbox_disables_all_docker_payload_and_estimates(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-docker-off-") as temp:
            stage = Path(temp) / "stage"
            stage.mkdir()
            report = {"docker": {
                "available": True, "containers": ["container"], "images": ["image:latest"],
                "volumes": ["volume"], "container_inspect": [], "volume_inspect": [], "warnings": []
            }}
            with patch.object(engine, "docker_inventory", side_effect=AssertionError("Docker inventory should not be traversed when disabled")):
                roots = engine.backup_roots({
                    "vm_disks": False, "waydroid_data": False,
                    "docker_images": False
                })
            self.assertFalse(any("/var/lib/docker/volumes/" in str(item) for item in roots))
            with patch.object(engine.shutil, "which", return_value="/usr/bin/docker"), \
                 patch.object(engine, "command", side_effect=AssertionError("Docker commands should not run")):
                estimate = engine.docker_payload_estimate({"docker_images": False})
            self.assertEqual(estimate["total_bytes"], 0)
            self.assertEqual(estimate["images_count"], 0)
            result = engine.export_docker(stage, report, options={"docker_images": False})
            self.assertEqual(result["images_saved"], 0)
            self.assertEqual(result["volumes_exported"], 0)
            self.assertFalse((stage / "migration" / "docker").exists())

    def test_docker_inspect_archive_preserves_configuration_for_reconstruction(self):
        inspect=[{
            "Id":"container-id",
            "Name":"/open-webui",
            "Config":{
                "Image":"openwebui/open-webui:0.13.5",
                "Env":["WEBUI_SECRET_KEY=KEEP_FOR_MIGRATION","OPENAI_API_KEY=KEEP_FOR_MIGRATION",
                       "OLLAMA_BASE_URL=http://ollama:11434"],
                "Cmd":["bash","start.sh"],"Entrypoint":["/entrypoint.sh"],
                "User":"0:0","WorkingDir":"/app/backend",
                "Labels":{"custom.project":"open-webui"},
            },
            "State":{"Status":"running","Running":True,"Pid":1234},
            "HostConfig":{
                "NetworkMode":"bridge",
                "PortBindings":{"8080/tcp":[{"HostIp":"127.0.0.1","HostPort":"3000"}]},
                "RestartPolicy":{"Name":"always"},
                "ExtraHosts":["host.docker.internal:host-gateway"],
                "Memory":1073741824,"CapDrop":["ALL"],
            },
            "Mounts":[{"Type":"volume","Name":"open-webui",
                       "Source":"/var/lib/docker/volumes/open-webui/_data",
                       "Destination":"/app/backend/data","RW":True}],
        }]
        volumes=[{"Name":"open-webui","Driver":"local",
                  "Mountpoint":"/var/lib/docker/volumes/open-webui/_data",
                  "Labels":{"com.docker.compose.project":"open-webui"},
                  "Options":{"type":"none","o":"bind"},"Scope":"local"}]
        networks=[{"Name":"web","Id":"network-id","Driver":"bridge",
                   "IPAM":{"Config":[{"Subnet":"172.28.0.0/16"}]},
                   "Options":{"com.docker.network.bridge.name":"br-web"},
                   "Labels":{"project":"open-webui"}}]
        self.assertEqual(engine.docker_container_inspect_for_restore(inspect),inspect)
        self.assertEqual(engine.docker_volume_inspect_for_restore(volumes),volumes)
        self.assertEqual(engine.docker_network_inspect_for_restore(networks),networks)
        with tempfile.TemporaryDirectory(prefix="mint-mm-docker-inspect-") as temp:
            stage=Path(temp)/"stage"
            stage.mkdir()
            docker={"available":True,"containers":[],"images":[],"volumes":[],"networks":[],
                    "container_inspect":inspect,"volume_inspect":volumes,"network_inspect":networks,
                    "warnings":[]}
            with patch.object(engine,"command",return_value=(0,"","")):
                engine.export_docker(stage,{"docker":docker},options={"docker_images":True})
            root=stage/"migration"/"docker"
            saved_container=json.loads((root/"container-inspect.json").read_text())
            saved_volume=json.loads((root/"volume-inspect.json").read_text())
            saved_network=json.loads((root/"network-inspect.json").read_text())
            self.assertEqual(saved_container,inspect)
            self.assertEqual(saved_volume,volumes)
            self.assertEqual(saved_network,networks)
            self.assertIn("KEEP_FOR_MIGRATION",json.dumps(saved_container))
            self.assertIn("com.docker.network.bridge.name",json.dumps(saved_network))

    def test_docker_inventory_captures_network_inspect(self):
        import json
        def fake_command(args,timeout=60,binary=False):
            if args[:3]==["docker","ps","-a"]:
                return 0,"web\tweb:latest\tUp 2 hours\n",""
            if args[:3]==["docker","image","ls"]:
                return 0,"",""
            if args[:3]==["docker","volume","ls"]:
                return 0,"web-data\n",""
            if args[:3]==["docker","network","ls"]:
                return 0,"web-net\tbridge\n",""
            if args[:2]==["docker","inspect"]:
                return 0,json.dumps([{"Name":"/web","Config":{"Env":["API_KEY=KEEP"]},
                                      "State":{"Running":False},"Mounts":[]}]),""
            if args[:3]==["docker","volume","inspect"]:
                return 0,json.dumps([{"Name":"web-data","Driver":"local","Labels":{"project":"web"}}]),""
            if args[:3]==["docker","network","inspect"]:
                return 0,json.dumps([{"Name":"web-net","Driver":"bridge",
                                      "IPAM":{"Config":[{"Subnet":"172.29.0.0/16"}]}}]),""
            return 0,"",""
        with patch.object(engine.shutil,"which",return_value="/usr/bin/docker"):
            with patch.object(engine,"command",side_effect=fake_command):
                inventory=engine.docker_inventory()
        self.assertEqual(inventory["container_inspect"][0]["Config"]["Env"],["API_KEY=KEEP"])
        self.assertEqual(inventory["network_inspect"][0]["IPAM"]["Config"][0]["Subnet"],"172.29.0.0/16")

    def test_docker_image_names_that_sanitize_identically_get_unique_files(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-docker-image-collision-") as temp:
            base = Path(temp)
            stage = base / "stage"
            stage.mkdir()
            images = ["repo/foo:tag", "repo_foo/tag"]
            docker = {
                "available": True,
                "containers": [], "images": [name + "\t100 MB" for name in images],
                "volumes": [], "networks": [], "container_inspect": [],
                "volume_inspect": [], "warnings": []
            }
            def fake_command(args, timeout=60, binary=False):
                if args[1] == "save":
                    Path(args[3]).write_text("synthetic image")
                    return 0, "", ""
                return 0, "", ""
            with patch.object(engine, "command", side_effect=fake_command):
                result = engine.export_docker(stage, {"docker": docker}, options={"docker_images": True})
            paths = (stage / "migration" / "docker" / "images.txt").read_text().splitlines()
            self.assertEqual(result["images_saved"], 2)
            self.assertEqual(len(paths), 2)
            self.assertNotEqual(Path(paths[0]).name, Path(paths[1]).name)
            self.assertTrue(all((stage / path).is_file() for path in paths))

    def test_docker_export_groups_multiple_tags_for_one_unique_image_id(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-docker-tags-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            docker={
                "available":True,"containers":[],
                "images":[
                    "repo/app:latest\t100 MB\tsha256:shared",
                    "repo/app:stable\t100 MB\tsha256:shared",
                    "repo/tool:latest\t200 MB\tsha256:other",
                ],
                "volumes":[],"networks":[],"container_inspect":[],
                "volume_inspect":[],"warnings":[]
            }
            save_calls=[]
            def fake_command(args,timeout=60,binary=False):
                if args[1]=="save":
                    save_calls.append(args)
                    Path(args[3]).write_text("synthetic image")
                    return 0,"",""
                return 0,"",""
            with patch.object(engine,"command",side_effect=fake_command):
                result=engine.export_docker(
                    stage,{"docker":docker},options={"docker_images":True}
                )
            self.assertEqual(engine.docker_image_unique_count(docker["images"]),2)
            self.assertEqual(result["images_saved"],2)
            self.assertEqual(len(save_calls),2)
            exported_refs=[args[4:] for args in save_calls]
            self.assertIn(["repo/app:latest","repo/app:stable"],exported_refs)
            paths=(stage/"migration"/"docker"/"images.txt").read_text().splitlines()
            self.assertEqual(len(paths),2)
            self.assertTrue(all((stage/path).is_file() for path in paths))

    def test_named_volume_uses_real_mountpoint_and_sparse_capable_restore(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-docker-mountpoint-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            mountpoint=base/"docker-volumes"/"appdata"/"_data"
            mountpoint.mkdir(parents=True)
            sparse=mountpoint/"sparse.db"
            with sparse.open("wb") as stream:
                stream.truncate(64*1024*1024)
                stream.seek(32*1024*1024)
                stream.write(b"volume-data")
            docker={
                "available":True,"containers":["app"],"images":[],
                "volumes":["appdata"],"networks":[],
                "container_inspect":[{
                    "Name":"/app","State":{"Running":False},
                    "Mounts":[{"Type":"volume","Name":"appdata","Destination":"/var/lib/app"}]
                }],
                "volume_inspect":[{"Name":"appdata","Mountpoint":str(mountpoint)}],
                "warnings":[]
            }
            commands=[]
            def fake_command(args,timeout=60,binary=False):
                commands.append(args)
                return 0,"",""
            with patch.object(engine,"docker_inventory",return_value=docker), \
                 patch.object(engine,"command",side_effect=fake_command):
                roots=engine.backup_roots({
                    "vm_disks":False,"waydroid_data":False,
                    "docker_images":True
                })
                result=engine.export_docker(stage,{"docker":docker},
                                            options={"docker_images":True})
            self.assertIn(mountpoint,roots)
            self.assertEqual(result["volumes_exported"],1)
            mapping=(stage/"migration"/"docker"/"volumes.txt").read_text().strip()
            self.assertEqual(mapping,f"appdata|{str(mountpoint).lstrip('/')}")
            self.assertFalse(any(cmd[:2]==["docker","cp"] for cmd in commands))
            self.assertFalse((stage/"migration"/"docker"/"volumes").exists())
            prompt=engine.restore_assistant.chatgpt_restore_prompt()
            self.assertIn("--numeric-owner --same-owner",prompt)
            self.assertIn("stop any container that uses the source",prompt)

    def test_mounted_docker_volume_maps_to_host_mountpoint_without_nested_staging(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-mounted-volume-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            mountpoint=base/"volumes"/"appdata"
            mountpoint.mkdir(parents=True)
            docker={
                "available":True,"containers":["app"],"images":[],
                "volumes":["appdata"],"networks":[],
                "container_inspect":[{
                    "Name":"/app","State":{"Running":False},
                    "Mounts":[{"Type":"volume","Name":"appdata","Destination":"/var/lib/app"}]
                }],
                "volume_inspect":[{"Name":"appdata","Mountpoint":str(mountpoint)}],
                "warnings":[]
            }
            with patch.object(engine,"command",return_value=(0,"","")):
                result=engine.export_docker(stage,{"docker":docker},
                                            options={"docker_images":True})
            self.assertEqual(result["volumes_exported"],1)
            mapping=(stage/"migration"/"docker"/"volumes.txt").read_text().strip()
            volume,rel=mapping.split("|",1)
            self.assertEqual(volume,"appdata")
            self.assertEqual(rel,str(mountpoint).lstrip("/"))
            self.assertFalse(rel.startswith("migration/migration/"))
            self.assertFalse(rel.startswith("migration/docker/volumes/"))

    def test_docker_capacity_estimate_is_conservative_for_image_layers(self):
        stats={"bytes":0,"files":0,"directories":0}
        benchmark={
            key:{"ratio":0.5,"throughput_bytes_second":1000,"throughput_human":"x",
                 "codec":"xz","level":"6","label":key}
            for key in ("standard","high","very_high")
        }
        docker={"images_bytes":1000,"volumes_bytes":1000}
        result=engine.estimate_compression(stats,benchmark,docker)
        expected_docker_bytes=1000*1.05+1000*0.5
        self.assertGreater(result["standard"]["archive_bytes"],expected_docker_bytes)
        self.assertAlmostEqual(result["standard"]["ratio"],0.5)
        self.assertGreaterEqual(result["standard"]["required_free_bytes"],
                                int(result["standard"]["archive_bytes"]*1.25))

    def test_bind_mount_sources_are_manifested_with_mountpoint_and_restore_prompt(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-bind-source-") as temp:
            base=Path(temp)
            stage=base/"stage"
            stage.mkdir()
            source=base/"mounted-data"
            source.mkdir()
            (source/"payload.txt").write_text("bind-mount-payload")
            docker={
                "available":True,"containers":["app"],"images":[],"volumes":[],
                "networks":[],"volume_inspect":[],
                "container_inspect":[{
                    "Name":"/app","State":{"Running":True},
                    "Mounts":[{"Type":"bind","Source":str(source),"Destination":"/data","RW":True}]
                }],
                "warnings":[]
            }
            def fake_command(args,timeout=60,binary=False):
                if args[0]=="findmnt":
                    return 0,"/srv/data\n",""
                if args[0]=="docker":
                    return 0,"",""
                raise AssertionError(f"Unexpected command: {args}")
            with patch.object(engine,"command",side_effect=fake_command):
                result=engine.export_docker(stage,{"docker":docker},options={"docker_images":True})
            self.assertTrue((stage/"migration"/"docker"/"bind-mounts.json").is_file())
            binds=json.loads((stage/"migration"/"docker"/"bind-mounts.json").read_text())
            self.assertEqual(binds[0]["source"],str(source))
            self.assertEqual(binds[0]["mountpoint"],"/srv/data")
            prompt=engine.restore_assistant.chatgpt_restore_prompt()
            self.assertIn("bind-mounts.json",prompt)
            self.assertIn("Adapt the bind paths",prompt)

    def test_orphan_docker_volume_is_included_and_has_restore_mapping(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-orphan-volume-") as temp:
            base = Path(temp)
            volume_data = base / "docker-volume" / "_data"
            volume_data.mkdir(parents=True)
            (volume_data / "database.sqlite").write_bytes(b"test-db" * 100)
            volume_name = "qa_orphan_volume"
            docker = {
                "available": True,
                "containers": [], "images": [], "volumes": [volume_name], "networks": [],
                "container_inspect": [],
                "volume_inspect": [{"Name": volume_name, "Mountpoint": str(volume_data)}],
                "warnings": []
            }
            with patch.object(engine, "docker_inventory", return_value=docker):
                roots = engine.backup_roots({
                    "vm_disks": False, "waydroid_data": False,
                    "docker_images": True
                })
            self.assertIn(volume_data, roots)

            stage = base / "stage"
            stage.mkdir()
            result = engine.export_docker(stage, {"docker": docker}, options={"docker_images": True})
            self.assertEqual(result["volumes_exported"], 1)
            mapping = (stage / "migration" / "docker" / "volumes.txt").read_text().strip()
            self.assertEqual(mapping, f"{volume_name}|{str(volume_data).lstrip('/')}")
            self.assertIn("docker/volumes.txt", engine.restore_assistant.chatgpt_restore_prompt())


if __name__ == "__main__":
    unittest.main()
