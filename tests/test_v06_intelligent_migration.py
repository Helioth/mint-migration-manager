import json
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine
import privileged_archive
import restore_package_tools
import software_discovery
import system_profile


class IntelligentMigrationV06Tests(unittest.TestCase):
    def test_default_archive_roots_are_data_only(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-roots-") as temp:
            home = Path(temp) / "home" / "tester"
            for name in ("Desktop", "Documents", "Pictures", "Projects"):
                (home / name).mkdir(parents=True)
            (home / "Applications" / "Amiga" / "vasm").mkdir(parents=True)
            (home / ".config" / "gh").mkdir(parents=True)
            (home / ".local" / "share").mkdir(parents=True)
            (home / ".local" / "state").mkdir(parents=True)
            (home / ".var" / "app").mkdir(parents=True)
            (home / ".mozilla").mkdir()
            (home / ".thunderbird").mkdir()
            (home / ".claude").mkdir()
            (home / ".config" / "NetworkManager").mkdir(parents=True)
            (home / ".ssh").mkdir()
            (home / ".gitconfig").write_text("[user]\\nname=test\\n")
            (home / ".npmrc").write_text("//registry.npmjs.org/:_authToken=dummy")
            with patch.object(engine, "HOME", home), \
                 patch.object(engine, "command", return_value=(1, "", "")):
                roots = engine.backup_roots({
                    "personal_data": True,
                    "theme_assets": False,
                    "local_applications": False,
                    "docker_images": False,
                    "vm_disks": False,
                    "waydroid_data": False,
                })
            resolved = {Path(x).resolve() for x in roots}
            self.assertIn((home / "Documents").resolve(), resolved)
            self.assertIn((home / "Projects").resolve(), resolved)
            self.assertIn((home / "Applications").resolve(), resolved)
            for path in (".ssh", ".config", ".local/share", ".local/state",
                         ".var/app", ".mozilla", ".thunderbird", ".claude",
                         ".gitconfig", ".npmrc"):
                self.assertIn((home / path).resolve(), resolved,path)
            self.assertNotIn(home.resolve(), resolved)
            for forbidden in ("/etc", "/opt", "/usr/local", "/var/lib/dpkg",
                              "/var/lib/flatpak", "/var/lib/snapd",
                              "/var/lib/waydroid", "/var/lib/libvirt/images",
                              "/var/cache/apt/archives"):
                self.assertNotIn(Path(forbidden), [Path(x) for x in roots])
            self.assertTrue(any(x.name == ".config" for x in map(Path, roots)))

    def test_system_connection_profiles_are_explicit_not_all_of_etc(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-network-roots-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            expected={
                Path("/etc/NetworkManager/system-connections"),
                Path("/etc/NetworkManager/NetworkManager.conf"),
                Path("/etc/wireguard"),Path("/etc/openvpn"),Path("/etc/ppp"),
            }
            original_lstat=Path.lstat
            def selected_lstat(path):
                if path in expected:
                    mode=stat.S_IFREG|0o600 if path.name=="NetworkManager.conf" else stat.S_IFDIR|0o700
                    return type("Stat",(),{"st_mode":mode})()
                return original_lstat(path)
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"command",return_value=(1,"","")):
                    with patch.object(Path,"lstat",new=selected_lstat):
                        roots=engine.backup_roots({
                            "personal_data":True,"theme_assets":False,"local_applications":False,
                            "include_downloads":False,"docker_images":False,
                            "vm_disks":False,"waydroid_data":False,
                        })
            rootset={Path(x) for x in roots}
            self.assertTrue(expected.issubset(rootset))
            self.assertNotIn(Path("/etc"),rootset)
            self.assertNotIn(Path("/etc/ssh"),rootset)
            self.assertNotIn(Path("/etc"),rootset)

    def test_waydroid_roots_are_kept_when_user_cannot_stat_them(self):
        with tempfile.TemporaryDirectory(prefix="mm-waydroid-roots-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            original_stat=Path.stat
            protected={Path("/var/lib/waydroid"),Path("/etc/waydroid")}
            def denied_stat(path,*args,**kwargs):
                if path in protected:
                    raise PermissionError("root-only fixture")
                return original_stat(path,*args,**kwargs)
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"command",return_value=(1,"","")):
                    with patch.object(Path,"lstat",new=denied_stat):
                        roots=engine.backup_roots({
                            "personal_data":False,"theme_assets":False,"include_downloads":False,
                            "local_applications":False,"docker_images":False,"vm_disks":False,
                            "waydroid_data":True,
                        })
            self.assertTrue(protected.issubset(set(roots)))

    def test_docker_roots_are_kept_when_user_cannot_stat_them(self):
        with tempfile.TemporaryDirectory(prefix="mm-docker-roots-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            bind=Path(temp)/"root-only-bind"
            volume=Path(temp)/"root-only-volume"
            docker={
                "containers":["web"],"volumes":["web-data"],
                "container_inspect":[{"Mounts":[{"Type":"bind","Source":str(bind)}]}],
                "volume_inspect":[{"Name":"web-data","Mountpoint":str(volume)}],
            }
            original_stat=Path.stat
            def denied_stat(path,*args,**kwargs):
                if path in {bind,volume}:
                    raise PermissionError("root-only fixture")
                return original_stat(path,*args,**kwargs)
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"command",return_value=(1,"","")):
                    with patch.object(Path,"stat",new=denied_stat):
                        with patch.object(Path,"lstat",new=denied_stat):
                            roots=engine.backup_roots({
                                "personal_data":False,"theme_assets":False,"include_downloads":False,
                                "local_applications":False,"docker_images":True,"vm_disks":False,
                                "waydroid_data":False,
                            },docker_meta=docker)
            self.assertTrue({bind,volume}.issubset(set(roots)))

    def test_inventory_keeps_docker_and_waydroid_roots_inaccessible_to_user(self):
        with tempfile.TemporaryDirectory(prefix="mm-service-root-inventory-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            bind=Path(temp)/"docker-bind"
            volume=Path(temp)/"docker-volume"
            protected={bind,volume,Path("/var/lib/waydroid"),Path("/etc/waydroid"),
                       Path("/var/lib/libvirt/images")}
            real_lstat=engine.os.lstat
            def denied_lstat(path,*args,**kwargs):
                if Path(path) in protected:
                    raise PermissionError("root-only service fixture")
                return real_lstat(path,*args,**kwargs)
            docker={
                "available":True,"containers":["web"],"images":[],"volumes":["web-data"],
                "networks":[],"container_inspect":[{"Mounts":[{"Type":"bind","Source":str(bind)}]}],
                "volume_inspect":[{"Name":"web-data","Mountpoint":str(volume)}],
                "network_inspect":[],
            }
            report={"virtual_machines":{},"docker":docker,"software_catalog":{},
                    "system_profile":{},"summary":{}}
            original_stat=Path.stat
            def denied_stat(path,*args,**kwargs):
                if path in protected:
                    raise PermissionError("root-only service fixture")
                return original_stat(path,*args,**kwargs)
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"command",return_value=(1,"","")):
                    with patch.object(Path,"stat",new=denied_stat):
                        with patch.object(Path,"lstat",new=denied_stat), \
                             patch.object(engine.os,"lstat",new=denied_lstat):
                            cache=engine.build_migration_inventory(report)
            self.assertTrue({str(bind),str(volume)}.issubset(
                set(cache["root_groups"]["docker_images"])))
            self.assertTrue({"/var/lib/waydroid","/etc/waydroid"}.issubset(
                set(cache["root_groups"]["waydroid_data"])))
            self.assertGreater(cache["unreadable"]["docker_images"],0)
            self.assertGreater(cache["unreadable"]["waydroid_data"],0)

    def test_missing_optional_waydroid_roots_are_not_reported_as_unreadable(self):
        with tempfile.TemporaryDirectory(prefix="mm-waydroid-missing-roots-") as temp:
            home=Path(temp)/"home"
            home.mkdir()
            original_lstat=Path.lstat
            missing={Path("/var/lib/waydroid"),Path("/etc/waydroid")}
            def missing_lstat(path):
                if path in missing:
                    raise FileNotFoundError(str(path))
                return original_lstat(path)
            with patch.object(engine,"HOME",home):
                with patch.object(engine,"command",return_value=(1,"","")):
                    with patch.object(Path,"lstat",new=missing_lstat):
                        roots=engine.backup_roots({
                            "personal_data":False,"theme_assets":False,"include_downloads":False,
                            "local_applications":False,"docker_images":False,"vm_disks":False,
                            "waydroid_data":True,
                        })
            self.assertFalse(missing.intersection(set(roots)))

    def test_mint_update_scout_source_and_history_are_explicit_local_app_roots(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-scout-roots-") as temp:
            home=Path(temp)/"home"
            (home/".local/share/mint-update-scout").mkdir(parents=True)
            (home/".local/state/mint-update-scout").mkdir(parents=True)
            # The folders follow XDG_*_HOME, as Scout does: here the default ones, whatever the test session says.
            with patch.object(engine,"HOME",home), patch.object(engine,"command",return_value=(1,"","")), \
                 patch.dict("os.environ",{"XDG_STATE_HOME":"","XDG_DATA_HOME":"","XDG_CONFIG_HOME":""}):
                roots=engine.backup_roots({
                    "personal_data":False,"theme_assets":False,"include_downloads":False,
                    "local_applications":True,"docker_images":False,"vm_disks":False,
                    "waydroid_data":False,
                })
            resolved={Path(x).resolve() for x in roots}
            self.assertIn((home/".local/share/mint-update-scout").resolve(),resolved)
            self.assertIn((home/".local/state/mint-update-scout").resolve(),resolved)
            self.assertNotIn(home.resolve(),resolved)
            self.assertNotIn((home/".local").resolve(),resolved)

    def test_personal_data_and_heavy_services_are_explicit_options(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-roots-off-") as temp:
            home = Path(temp) / "home"
            (home / "Documents").mkdir(parents=True)
            with patch.object(engine, "HOME", home), \
                 patch.object(engine, "command", return_value=(1, "", "")):
                roots = engine.backup_roots({
                    "personal_data": False, "theme_assets": False,
                    "local_applications": False, "docker_images": False,
                    "vm_disks": False, "waydroid_data": False,
                })
            self.assertEqual(roots, [])

    def test_selected_roots_preserve_connection_files_but_exclude_regenerable_trees(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-selected-roots-") as temp:
            home=Path(temp)/"home"
            kept=("Applications/app/.env","Applications/app/.env.production",
                  "Applications/app/.ssh/id_ed25519","Projects/repo/.npmrc",
                  "Projects/repo/.git-credentials","Applications/app/deploy.pem",
                  "Applications/app/client.key","Applications/app/.config/settings.json",
                  ".ssh/id_ed25519",".local/share/keyrings/login.keyring",
                  # A folder merely called .cache in a project proves nothing.
                  "Applications/repo/.cache/tool/cache.db")
            regenerable=("Applications/repo/node_modules/pkg/index.js",
                         "Applications/repo/.venv/bin/python",
                         "Applications/repo/.venv/lib/python3.12/site-packages/mod.py",
                         "Applications/repo/__pycache__/mod.pyc",".cache/app/data")
            for name in (*kept,*regenerable):
                (home/name).parent.mkdir(parents=True,exist_ok=True)
                (home/name).write_text("payload")
            (home/"Applications/repo/package.json").write_text("{}")
            (home/"Applications/repo/.venv/pyvenv.cfg").write_text("home = /usr/bin\n")
            with patch.object(engine,"HOME",home), patch.object(engine,"command",return_value=(1,"","")):
                cache=engine.build_migration_inventory({"software_catalog":{}})
            found={path for path,_identity,_size,_groups in cache["entries"]}
            for name in kept:
                self.assertIn(str(home/name),found)
            for name in regenerable:
                self.assertNotIn(str(home/name),found)
        self.assertTrue(engine.ExclusionPolicy.forbidden("/etc/shadow"))
        self.assertTrue(engine.ExclusionPolicy.forbidden("/etc/machine-id"))

    def test_dconf_exports_are_text_and_profile_keeps_time_policy(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-profile-") as temp:
            migration = Path(temp) / "migration"
            profile = {
                "schema_version": 1,
                "time": {"timezone": "Europe/Zurich", "ntp_enabled": True},
                "session": {"desktop": "X-Cinnamon", "desktop_version": "6.4"},
                "desktop_settings": {"files": {"/org/cinnamon/":
                    "system-profile/desktop/org__cinnamon.dconf"}},
                "_dconf_exports": {"/org/cinnamon/": "[desktop]\nfont-name='Sans 10'"},
            }
            system_profile.write_system_profile(migration, profile)
            parsed = json.loads((migration / "SYSTEM-PROFILE.json").read_text())
            self.assertEqual(parsed["time"]["timezone"], "Europe/Zurich")
            self.assertTrue(parsed["time"]["ntp_enabled"])
            dconf = migration / "system-profile" / "desktop" / "org__cinnamon.dconf"
            self.assertIn("font-name", dconf.read_text())
            self.assertFalse((migration / "system-profile" / "user").exists())

    def test_wallpaper_extraction_only_accepts_existing_home_file(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-wallpaper-") as temp:
            wallpaper = Path(temp) / "wallpaper.jpg"
            wallpaper.write_bytes(b"image")
            payload = "[desktop]\npicture-uri='file://" + str(wallpaper) + "'"
            with patch.object(system_profile.Path, "home", return_value=Path(temp)):
                found = system_profile._wallpaper_assets({"/org/gnome/desktop/background/": payload})
            self.assertEqual(found, [str(wallpaper.resolve())])

    def test_python_desktop_launcher_resolves_script_not_interpreter(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-python-launcher-") as temp:
            script=Path(temp)/"mint_update_scout.py"
            script.write_text("print('ok')",encoding="utf-8")
            self.assertEqual(software_discovery._exec_target(f"/usr/bin/python3 {script}"),str(script.resolve()))
            self.assertEqual(software_discovery._exec_target("/usr/bin/python3 -m http.server"),"")

    def test_project_metadata_never_promotes_install_scripts_to_official_website(self):
        with tempfile.TemporaryDirectory(prefix="mm-project-website-") as temp:
            root=Path(temp)
            (root/"README.md").write_text(
                "Project: https://github.com/Helioth/mint-update-scout\n"
                "Installer: https://ollama.com/install.sh\n", encoding="utf-8")
            slug,website,proof=software_discovery._read_project_metadata(root,"Mint Update Scout")
            self.assertEqual(slug,"Helioth/mint-update-scout")
            self.assertEqual(website,"")
            self.assertTrue(proof)
            self.assertEqual(software_discovery._safe_official_website("https://ollama.com/install.sh"),"")
            self.assertEqual(software_discovery._safe_official_website("https://example.org/"),"https://example.org")

    def test_mint_update_scout_history_is_read_only_and_exact_id_matched(self):
        with tempfile.TemporaryDirectory(prefix="mm-scout-history-") as temp:
            root=Path(temp)
            home=root/"home"
            (home/".local/share/mint-update-scout").mkdir(parents=True)
            db_path=root/"history.sqlite3"
            db=sqlite3.connect(db_path)
            db.execute("""CREATE TABLE version_history(
                item_id TEXT NOT NULL,kind TEXT NOT NULL,version TEXT NOT NULL,
                first_seen_at REAL NOT NULL,last_seen_at REAL NOT NULL,
                source_date TEXT,source TEXT NOT NULL DEFAULT '')""")
            now=__import__("time").time()
            db.executemany("INSERT INTO version_history VALUES(?,?,?,?,?,?,?)",[
                ("manual:mint-update-scout","installed","0.56",now,now,"","GitHub — Helioth/mint-update-scout"),
                ("manual:mint-update-scout","available","0.57",now,now,"","GitHub — Helioth/mint-update-scout"),
            ])
            db.commit()
            db.close()
            entry={
                "Name":"Mint Update Scout",
                "Exec":str(home/".local/share/mint-update-scout/mint_update_scout.py"),
                "desktop_file":str(home/".local/share/applications/mint-update-scout.desktop"),
                "URL":"",
            }
            with patch.object(software_discovery.Path,"home",return_value=home), \
                 patch.object(software_discovery,"_desktop_entries",return_value=[entry]), \
                 patch.object(software_discovery,"_exec_target",return_value=entry["Exec"]), \
                 patch.object(software_discovery,"_git_project",
                              return_value=("Helioth/mint-update-scout",
                                            str(home/".local/share/mint-update-scout"),
                                            "git remote origin")), \
                 patch.object(software_discovery,"_read_project_metadata",return_value=("","","")), \
                 patch.object(software_discovery,"_latest_github_release",return_value={}):
                catalog=software_discovery.discover_software(
                    {"pip_global":["Pillow==10.0","demo-package==2.1"]},
                    scout_database_path=db_path)
            item=next(x for x in catalog["items"] if x["name"]=="Mint Update Scout")
            self.assertEqual(item["update_scout"]["installed_version"],"0.56")
            self.assertEqual(item["update_scout"]["available_version"],"0.57")
            self.assertTrue(item["update_scout"]["fresh"])
            self.assertTrue(catalog["mint_update_scout"]["read_only"])
            self.assertEqual(catalog["mint_update_scout"]["matched_items"],1)
            self.assertEqual(
                [(x["name"],x["version"]) for x in catalog["python_global_reference"]],
                [("Pillow","10.0"),("demo-package","2.1")])
            db_after=sqlite3.connect(db_path)
            count=db_after.execute("SELECT COUNT(*) FROM version_history").fetchone()[0]
            db_after.close()
            self.assertEqual(count,2)

    def test_unreadable_details_are_counted_per_root_not_per_category(self):
        first="/home/tester/Documents/private"
        second="/home/tester/.config/app"
        cache={
            "entries":[],"inode_sizes":{},
            "unreadable":{"personal_data":3},
            "unreadable_by_root":{first:2,second:1},
            "root_groups":{"personal_data":[first,second]},
            "root_is_dir":{first:True,second:True},
            "extra_bytes":{},"extra_files":{},"docker_estimate":{},
        }
        options={key:False for key in engine.MIGRATION_OPTION_ORDER}
        options["personal_data"]=True
        summary=engine.summarize_migration_inventory(cache,options)
        values={row["path"]:row["unreadable"] for row in summary["by_root"]}
        self.assertEqual(values,{first:2,second:1})
        self.assertEqual(summary["unreadable"],3)

    def test_software_discovery_uses_verified_github_release_and_versions(self):
        entry = {
            "Name": "Demo Tool",
            "Exec": "/opt/demo-tool/bin/demo-tool",
            "desktop_file": "/usr/share/applications/demo-tool.desktop",
            "URL": "",
        }
        release = {
            "tag": "v1.4.0",
            "published_at": "2026-11-25T10:00:00Z",
            "release_url": "https://github.com/Helioth/demo-tool/releases/tag/v1.4.0",
            "assets": [{"name": "demo-tool-linux-amd64.tar.gz", "size": 12345,
                        "download_url": "https://github.com/Helioth/demo-tool/releases/download/v1.4.0/demo-tool-linux-amd64.tar.gz"}],
            "discovery_method": "GitHub Releases API",
        }
        with patch.object(software_discovery, "_desktop_entries", return_value=[entry]), \
             patch.object(software_discovery, "_exec_target", return_value=entry["Exec"]), \
             patch.object(software_discovery, "_git_project",
                          return_value=("Helioth/demo-tool", "/opt/demo-tool", "git remote origin")), \
             patch.object(software_discovery, "_read_project_metadata", return_value=("", "", "")), \
             patch.object(software_discovery, "_latest_github_release", return_value=release), \
             patch.object(software_discovery, "_repo_version", return_value="1.2.0"):
            catalog = software_discovery.discover_software({
                "apt_manual": ["git"],
                "dpkg": [{"name": "git", "version": "1:2.43.0-1", "installed_size_bytes": 1000}],
                "flatpak": ["org.example.App\t2.1\tstable\tx86_64\tflathub\tsystem\tapp/org.example.App/x86_64/stable"],
                "snap": [], "pipx": {}, "vscode": [], "npm_global": [],
                "cargo": [], "ollama": [],
            })
        demo = next(x for x in catalog["items"] if x["name"] == "Demo Tool")
        apt = next(x for x in catalog["items"] if x["name"] == "git")
        flatpak = next(x for x in catalog["items"] if x["name"] == "org.example.App")
        self.assertEqual(demo["repository"], "Helioth/demo-tool")
        self.assertEqual(demo["current_version"], "1.2.0")
        self.assertEqual(demo["latest_version"], "v1.4.0")
        self.assertEqual(demo["status"], "manual update to be reviewed")
        self.assertTrue(demo["latest_release_url"].startswith("https://github.com/"))
        self.assertEqual(apt["current_version"], "1:2.43.0-1")
        self.assertEqual(flatpak["origin"], "flathub")

    def test_name_only_match_does_not_claim_github_provenance(self):
        entry = {
            "Name": "Lookalike",
            "Exec": "/home/tester/Applications/lookalike",
            "desktop_file": "/home/tester/.local/share/applications/lookalike.desktop",
            "URL": "",
        }
        with patch.object(software_discovery, "_desktop_entries", return_value=[entry]), \
             patch.object(software_discovery, "_exec_target",
                          return_value="/home/tester/Applications/lookalike"), \
             patch.object(software_discovery, "_search_github_exact", return_value=("","")), \
             patch.object(software_discovery.Path, "home", return_value=Path("/home/tester")), \
             patch.object(software_discovery, "_git_project",
                          return_value=("", "/home/tester/Applications", "")), \
             patch.object(software_discovery, "_read_project_metadata",
                          return_value=("", "", "")):
            catalog = software_discovery.discover_software({})
        match = next(x for x in catalog["items"] if x["name"] == "Lookalike")
        self.assertEqual(match["repository"], "")
        self.assertTrue(match["local_copy_required"])

    def test_local_application_roots_only_copy_first_level_apps_and_single_appimages(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-local-apps-") as temp:
            home=Path(temp)
            applications=home/"Applications"
            app_folder=applications/"PortableEditor"
            app_folder.mkdir(parents=True)
            executable=app_folder/"portable-editor"
            executable.write_text("binary")
            appimages=home/"AppImages"
            appimages.mkdir()
            image=appimages/"Graphics.AppImage"
            image.write_bytes(b"appimage")
            other=appimages/"unrelated.txt"
            other.write_text("not an application")
            system_app=Path(temp)/"opt"/"manual-app"
            system_app.mkdir(parents=True)
            bin_dir=home/"bin"
            bin_dir.mkdir()
            keyboard=bin_dir/"clavier-ch-fr.sh"
            keyboard.write_text("#!/bin/bash\\nsetxkbmap ch fr\\n")
            local_bin=home/".local/bin"
            local_bin.mkdir(parents=True)
            local_launcher=local_bin/"local-tool"
            local_launcher.write_text("#!/bin/bash\\necho tool\\n")
            games=home/".local/share/games/uzdoom"
            games.mkdir(parents=True)
            game_launcher=games/"start_doom.sh"
            game_launcher.write_text("#!/bin/bash\\n")
            registry={"items":[
                {"name":"PortableEditor","local_copy_required":True,"target_path":str(executable)},
                {"name":"Graphics","local_copy_required":True,"target_path":str(image)},
                {"name":"SystemApp","local_copy_required":True,"target_path":str(system_app)},
                {"name":"Clavier","local_copy_required":True,"target_path":str(keyboard)},
                {"name":"Local tool","local_copy_required":True,"target_path":str(local_launcher)},
                {"name":"Doom","local_copy_required":True,"target_path":str(game_launcher)},
            ]}
            with patch.object(software_discovery.Path,"home",return_value=home):
                roots={Path(x).resolve() for x in software_discovery.local_application_roots(registry)}
            self.assertEqual(roots,{
                app_folder.resolve(),image.resolve(),keyboard.resolve(),
                local_launcher.resolve(),games.resolve(),
            })
            self.assertFalse(registry["items"][2]["local_copy_required"])
            self.assertNotIn((home/".local").resolve(),roots)

    def test_npx_launcher_parser_recognizes_latest_without_execution(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-npx-") as temp:
            wrapper=Path(temp)/"remote-desktop-commander"
            wrapper.write_text(
                "#!/bin/bash\\nexec x-terminal-emulator -e bash -lc "
                "'npx @wonderwhy-er/desktop-commander@latest remote'\\n"
            )
            self.assertEqual(
                software_discovery._npx_launcher_package(str(wrapper)),
                ("@wonderwhy-er/desktop-commander","latest"),
            )

    def test_vocalinux_version_parser_recognizes_semver_output(self):
        with patch.object(software_discovery.shutil,"which",return_value="/usr/bin/vocalinux"), \
             patch.object(software_discovery,"_run",return_value="vocalinux 0.19.0"):
            result=software_discovery._vocalinux_install_context()
        self.assertEqual(result[0],"VocaHQ/vocalinux")
        self.assertEqual(result[3],"0.19.0")

    def test_walk_inventory_counts_a_single_file_root(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-single-file-") as temp:
            source=Path(temp)/"clavier-ch-fr.sh"
            payload=b"#!/bin/bash\\nsetxkbmap ch fr\\n"*20
            source.write_bytes(payload)
            result=engine.walk_inventory([source])
            self.assertEqual(result["files"],1)
            self.assertEqual(result["by_root"][0]["files"],1)
            self.assertEqual(result["bytes"],engine.inventory_file_bytes(source,source.stat()))

    def test_archive_writer_adds_a_single_file_root(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-single-file-tar-") as temp:
            base=Path(temp)
            source=base/"local-tool.sh"
            source.write_text("#!/bin/bash\\necho tool\\n")
            archive=base/"payload.tar"
            warnings=[]
            stats={"items":0,"files":0,"bytes":0}
            with tarfile.open(archive,"w") as tf:
                privileged_archive.add_tree(
                    tf,source,"home/tester/.local/bin/local-tool.sh",warnings,stats
                )
            with tarfile.open(archive,"r") as tf:
                names=tf.getnames()
                member=tf.extractfile("home/tester/.local/bin/local-tool.sh")
                self.assertEqual(member.read(),source.read_bytes())
            self.assertEqual(names,["home/tester/.local/bin/local-tool.sh"])
            self.assertEqual(stats["files"],1)
            self.assertEqual(warnings,[])

    def test_npx_launcher_is_reinstalled_from_npm_not_copied(self):
        entry={
            "Name":"Remote Desktop Commander",
            "Exec":"/home/tester/.local/bin/remote-desktop-commander",
            "desktop_file":"/home/tester/.local/share/applications/remote-desktop-commander.desktop",
            "URL":"",
        }
        with patch.object(software_discovery,"_desktop_entries",return_value=[entry]), \
             patch.object(software_discovery,"_exec_target",return_value=entry["Exec"]), \
             patch.object(software_discovery,"_npx_launcher_package",
                          return_value=("@wonderwhy-er/desktop-commander","latest")), \
             patch.object(software_discovery,"_npm_latest_release",return_value={
                 "version":"0.1.0","published_at":"2026-12-01T12:00:00Z",
                 "url":"https://www.npmjs.com/package/@wonderwhy-er/desktop-commander",
             }):
            catalog=software_discovery.discover_software({})
        item=next(x for x in catalog["items"] if x["name"]=="Remote Desktop Commander")
        self.assertEqual(item["installer_kind"],"npm")
        self.assertEqual(item["npm_package"],"@wonderwhy-er/desktop-commander")
        self.assertEqual(item["latest_version"],"0.1.0")
        self.assertFalse(item.get("local_copy_required",False))
        self.assertIn("npx @latest",item["status"])

    def test_vocalinux_uses_official_repository_and_skips_virtualenv_copy(self):
        entry={
            "Name":"Vocalinux",
            "Exec":"/home/tester/.local/bin/vocalinux-gui",
            "desktop_file":"/home/tester/.local/share/applications/vocalinux.desktop",
            "URL":"",
        }
        release={
            "tag":"v0.20.0","published_at":"2026-12-01T12:00:00Z",
            "release_url":"https://github.com/VocaHQ/vocalinux/releases/tag/v0.20.0",
            "assets":[],"discovery_method":"GitHub Releases API",
        }
        with patch.object(software_discovery.Path,"home",return_value=Path("/home/tester")), \
             patch.object(software_discovery,"_desktop_entries",return_value=[entry]), \
             patch.object(software_discovery,"_exec_target",return_value=entry["Exec"]), \
             patch.object(software_discovery,"_vocalinux_install_context",
                          return_value=("VocaHQ/vocalinux","/home/tester/.local/share/vocalinux-install",
                                        "git remote origin","0.19.0")), \
             patch.object(software_discovery,"_latest_github_release",return_value=release):
            catalog=software_discovery.discover_software({})
        item=next(x for x in catalog["items"] if x["name"]=="Vocalinux")
        self.assertEqual(item["repository"],"VocaHQ/vocalinux")
        self.assertEqual(item["current_version"],"0.19.0")
        self.assertEqual(item["latest_version"],"v0.20.0")
        self.assertFalse(item.get("local_copy_required",False))
        self.assertIn("virtualenv",item["reinstall_recommendation"])
        self.assertIn("models",item["runtime_data_policy"])

    def test_option_inventory_is_scanned_once_and_checkbox_filter_is_memory_only(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-option-cache-") as temp:
            base=Path(temp)
            home=base/"home"
            documents=home/"Documents"
            downloads=home/"Downloads"
            themes=home/".themes"
            applications=home/"Applications"/"PortableApp"
            other=home/"MesComptes"
            vm=base/"vm-images"
            waydroid=base/"waydroid"
            docker_bind=documents/"docker-bind"
            for folder in (documents,downloads,themes,applications,other,vm,waydroid,docker_bind):
                folder.mkdir(parents=True,exist_ok=True)
            payloads={
                documents/"letter.txt":b"documents",
                docker_bind/"db.dat":b"dockerdata",
                downloads/"archive.zip":b"downloads",
                themes/"theme.css":b"theme",
                applications/"app.bin":b"application",
                other/"declaration.txt":b"unknown folder",
                vm/"guest.qcow2":b"virtualmachine",
                waydroid/"data.img":b"waydroid",
            }
            for path,data in payloads.items():
                path.write_bytes(data)

            def fake_roots(options,*args,**kwargs):
                if options.get("personal_data"):
                    return [documents]
                if options.get("include_downloads"):
                    return [downloads]
                if options.get("other_home"):
                    return [other]
                if options.get("theme_assets"):
                    return [themes]
                if options.get("local_applications"):
                    return [applications]
                if options.get("docker_images"):
                    return [docker_bind]
                if options.get("vm_disks"):
                    return [vm]
                if options.get("waydroid_data"):
                    return [waydroid]
                return []

            docker_estimate={
                "images_bytes":50,"images_count":1,
                "volumes_bytes":0,"volumes_count":0,
                "volume_details":[],"bind_details":[],
                "total_bytes":50,"total_human":"50 o",
            }
            report={
                "docker":{},"virtual_machines":{"disk_files":[]},
                "software_catalog":{},"system_profile":{},
                "summary":{},
            }
            with patch.object(engine,"HOME",home), \
                 patch.object(engine,"backup_roots",side_effect=fake_roots), \
                 patch.object(engine,"command",
                              return_value=(0,str(downloads),"")), \
                 patch.object(engine.system_collector,"collect",return_value={
                     "items":[{"path":"/etc/fstab"}],"not_copied":[],"unreadable":[],"bytes":7}), \
                 patch.object(engine,"docker_payload_estimate",
                              return_value=docker_estimate):
                cache=engine.build_migration_inventory(report)

            all_options={key:True for key in engine.MIGRATION_OPTION_ORDER}
            all_plan=engine.summarize_migration_inventory(cache,all_options)
            # One Docker image (50) and one system file (7) are not in the home.
            self.assertEqual(all_plan["files"],len(payloads)+2)
            self.assertEqual(all_plan["bytes"],sum(len(x) for x in payloads.values())+50+7)
            self.assertEqual(set(all_plan["rows"]),set(engine.MIGRATION_OPTION_ORDER))
            self.assertTrue(all(all_plan["rows"][key]["files"]>0
                                for key in engine.MIGRATION_OPTION_ORDER))
            self.assertEqual(
                sum(row["files"] for row in all_plan["rows"].values()),
                all_plan["files"],
            )
            self.assertEqual(
                sum(row["bytes"] for row in all_plan["rows"].values()),
                all_plan["bytes"],
            )
            self.assertEqual(all_plan["rows"]["personal_data"]["files"],1)
            self.assertEqual(all_plan["rows"]["docker_images"]["files"],2)

            # After the one scan, changing a checkbox must not call backup_roots,
            # run walk_inventory, or invoke any external command.
            selected={key:False for key in engine.MIGRATION_OPTION_ORDER}
            selected["docker_images"]=True
            with patch.object(engine,"backup_roots",side_effect=AssertionError("filesystem selection rebuilt")), \
                 patch.object(engine,"walk_inventory",side_effect=AssertionError("filesystem walked")), \
                 patch.object(Path,"stat",side_effect=AssertionError("stat invoked after inventory")), \
                 patch.object(engine,"command",side_effect=AssertionError("subprocess launched")):
                # The interactive GTK path must not even construct pathlib
                # objects for the diagnostic by-root report.
                with patch.object(engine, "Path",
                                  side_effect=AssertionError("pathlib used during checkbox recalculation")):
                    instant=engine.summarize_migration_inventory(
                        cache, selected, include_root_details=False
                    )
                self.assertEqual(instant["rows"]["docker_images"]["files"],2)
                self.assertEqual(instant["rows"]["docker_images"]["bytes"],len(b"dockerdata")+50)
                self.assertEqual(instant["by_root"], [])
                self.assertEqual(instant["paths"], [])

                docker_only=engine.summarize_migration_inventory(cache,selected)
                self.assertEqual(docker_only["rows"]["personal_data"]["files"],0)
                self.assertEqual(docker_only["rows"]["personal_data"]["bytes"],0)
                self.assertEqual(docker_only["rows"]["docker_images"]["files"],2)
                self.assertEqual(docker_only["rows"]["docker_images"]["bytes"],len(b"dockerdata")+50)
                self.assertEqual(docker_only["files"],2)
                self.assertEqual(docker_only["bytes"],len(b"dockerdata")+50)

                none=engine.summarize_migration_inventory(
                    cache,{key:False for key in engine.MIGRATION_OPTION_ORDER})
                for key in engine.MIGRATION_OPTION_ORDER:
                    self.assertEqual(none["rows"][key]["files"],0)
                    self.assertEqual(none["rows"][key]["bytes"],0)
                self.assertEqual(none["files"],0)
                self.assertEqual(none["bytes"],0)

    def test_backup_plan_default_does_not_start_compression_benchmarks(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-no-benchmark-") as temp:
            source=Path(temp)/"document.txt"
            source.write_text("a" * 4096)
            with patch.object(engine,"benchmark_compression",
                              side_effect=AssertionError("compression benchmark called")):
                plan=engine.backup_plan(
                    {},roots=[source],vm_meta={"disk_files":[]}
                )
            self.assertIsNone(plan["compression_benchmark"])
            self.assertEqual(plan["compression_estimates"],{})
            self.assertGreaterEqual(
                plan["required_free_bytes"],
                int(plan["bytes"]*1.25+512*1024*1024),
            )

    def test_window_and_tabs_follow_requested_order_without_extra_dashboard(self):
        from pathlib import Path
        ui=Path(__file__).parents[1]/"mint_migration_manager.py"
        source=ui.read_text(encoding="utf-8")
        build=source[source.index("def _build(self):"):source.index("def _page(self):")]
        expected=[
            'Gtk.Label(label="Create a package")',
            'Gtk.Label(label="Cleanup")',
            'Gtk.Label(label="Information")',
            'Gtk.Label(label="Activity log")',
            'Gtk.Label(label="Version")',
        ]
        positions=[build.index(item) for item in expected]
        self.assertEqual(positions,sorted(positions))
        self.assertNotIn("Overview",build)
        self.assertNotIn("Analyse the whole PC",source)
        self.assertIn('title=f"Mint Migration Manager v{APP_VERSION}"',source)
        self.assertNotIn("set_icon_from_file",source)
        self.assertNotIn('header.props.subtitle',source)
        self.assertNotIn("Detailed inventory · complete copy · guided restoration",source)
        self.assertNotIn("Create a smart migration package",source)

    def test_checkbox_updates_are_synchronous_and_do_not_spawn_threads_or_backup_plan(self):
        from pathlib import Path
        source=(Path(__file__).parents[1]/"mint_migration_manager.py").read_text(encoding="utf-8")
        start=source.index("def options_changed(")
        end=source.index("def selected_compression_profile(",start)
        body=source[start:end]
        self.assertIn("summarize_migration_inventory",body)
        self.assertNotIn("threading.Thread",body)
        self.assertNotIn("backup_plan(",body)
        self.assertNotIn("benchmark_compression",body)
        self.assertIn("for key in engine.MIGRATION_OPTION_ORDER",source)

    def test_task_completion_always_clears_progress_and_returns_ready(self):
        from pathlib import Path
        source=(Path(__file__).parents[1]/"mint_migration_manager.py").read_text(encoding="utf-8")
        start=source.index("def _set_busy(")
        end=source.index("def _progress_update(",start)
        reset=source[start:end]
        self.assertIn('status_text = message if busy and message else "Ready"',reset)
        self.assertIn("self.progress.set_fraction(0)",reset)
        self.assertIn('self.progress_text.set_text("")',reset)
        for method,next_method in (
            ("_scan_done","options_changed"),
            ("_backup_done","update_from_github"),
            ("_update_done","main"),
        ):
            a=source.index("def "+method+"(")
            b=source.index("def "+next_method+"(",a) if "def "+next_method+"(" in source[a:] else len(source)
            self.assertIn("self._set_busy(False)",source[a:b])

    def test_new_restore_menu_has_one_remote_reconstruction_method(self):
        menu = restore_package_tools.menu_script()
        self.assertIn("RESTORE-CHATGPT.sh", menu)
        self.assertIn("Reconstruction with ChatGPT and Remote Desktop Commander", menu)
        self.assertNotIn("RESTORE-GUIDED.sh", menu)
        self.assertNotIn("Guided local restoration", menu)
        result = subprocess.run(["bash", "-n"], input=menu, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_write_metadata_creates_new_catalogue_layout(self):
        with tempfile.TemporaryDirectory(prefix="mm-v06-metadata-") as temp:
            stage = Path(temp) / "stage"
            stage.mkdir()
            report = {
                "packages": {
                    "apt_manual": ["git"], "flatpak": [], "vscode": [],
                    "ollama": [], "snap": [], "pipx": {}, "pip_global": [],
                    "npm_global": [], "cargo": [], "dpkg": [],
                },
                "summary": {}, "coverage": {},
                "system": {"distribution": "Linux Mint", "version": "22.3",
                           "architecture": "x86_64"},
                "system_profile": {
                    "source": {"distribution": "Linux Mint"},
                    "session": {"desktop": "X-Cinnamon"},
                    "time": {"timezone": "Europe/Zurich", "ntp_enabled": True},
                    "desktop_settings": {"files": {}},
                    "_dconf_exports": {},
                },
                "software_catalog": {
                    "schema_version": 1,
                    "items": [{"name": "git", "installer_kind": "apt",
                               "current_version": "2.43.0", "confidence": "high"}],
                    "counts_by_installer": {"apt": 1},
                    "requires_manual_review": [],
                },
                "migration_options": {"personal_data": True, "docker_images": False},
                "backup_plan": {
                    "home_archive_path": "",
                    "archive_roots": [{"source_path": "/home/tester/Documents",
                                       "archive_path": "home/tester/Documents",
                                       "category": "home_files", "files": 2, "bytes": 100}],
                    "files": 2, "bytes": 100,
                },
                "source_home": "/home/tester",
                "system_reference_files": [],
                "configuration_locations": [],
                "desktop_launchers": [],
                "local_executables": [],
                "docker": {"available": False, "images": [], "containers": [],
                           "volumes": [], "networks": [], "container_inspect": [],
                           "volume_inspect": []},
                "virtual_machines": {"available": False, "guests": [], "pools": [],
                                     "storage": [], "warnings": [], "disk_files": []},
                "warnings": [],
            }
            engine.write_metadata(stage, report)
            migration = stage / "migration"
            self.assertTrue((migration / "SYSTEM-PROFILE.json").is_file())
            self.assertTrue((migration / "software" / "SOFTWARE-CATALOG.json").is_file())
            self.assertTrue((migration / "software" / "SOFTWARE-CATALOG.md").is_file())
            self.assertTrue((migration / "data-roots.json").is_file())
            self.assertFalse((migration / "system" / "etc").exists())
            self.assertFalse((migration / "home" / "tester" / ".config").exists())
            catalog = json.loads((migration / "RESTORE-CATALOG.json").read_text())
            self.assertEqual(catalog["migration_strategy"], "rebuild-and-selective-data-transfer")
            self.assertEqual(catalog["data_roots"][0]["archive_path"], "home/tester/Documents")
            self.assertEqual(catalog["system_profile"]["time"]["timezone"], "Europe/Zurich")
            self.assertEqual(catalog["software"]["items"][0]["name"], "git")


if __name__ == "__main__":
    unittest.main()
