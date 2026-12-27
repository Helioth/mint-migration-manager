"""Build a human- and agent-readable, secret-minimizing restore catalog."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import apt_profile
import system_collector

# Files of the extracted package that hold what this catalogue only counts.
PACKAGE_FILES = {
    "data_roots": "migration/data-roots.json",
    "not_included": "migration/NOT-INCLUDED.md",
    "system_config_index": system_collector.ARCHIVE_INDEX,
    "system_config_files": system_collector.ARCHIVE_FILES,
    "apt_added": "migration/packages/apt-added.txt",
    "apt_local_deb": "migration/packages/apt-local-deb.txt",
    "foreign_architectures": "migration/packages/foreign-architectures.txt",
    "flatpak_remotes": "migration/packages/flatpak-remotes.txt",
}


def _rows(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def human_size(value: Any) -> str:
    if not isinstance(value, int) or value < 0:
        return "—"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:,.1f} {unit}"
        size /= 1024
    return "—"


def ollama_model_records(packages: dict[str, Any]) -> list[dict[str, Any]]:
    """One record per Ollama model: what “ollama list” named, completed by the manifests read
    on disk (size, identifier, digest, models with the same weights). The models themselves are
    downloaded again; a Modelfile is kept for each one when the server could give it."""
    on_disk = {model.get("name"): model for model in packages.get("ollama_models") or []
               if isinstance(model, dict) and model.get("name")}
    names = []
    for row in _rows(packages.get("ollama", [])):
        name = row.split()[0]
        if name.lower() not in {"name", "model"} and name not in names:
            names.append(name)
    names += [name for name in on_disk if name not in names]
    recipes = packages.get("ollama_modelfiles") or {}
    records = []
    for name in names:
        model = on_disk.get(name) or {}
        records.append({"name": name, "bytes": model.get("bytes"), "id": model.get("id", ""),
                        "digest": model.get("digest", ""),
                        "same_weights_as": list(model.get("same_weights_as") or []),
                        "modelfile_kept": name in recipes})
    return records


def build_restore_catalog(report: dict[str, Any]) -> dict[str, Any]:
    """Create a sanitized map; never copy raw inspect objects or secret values."""
    plan = report.get("backup_plan", {})
    packages = report.get("packages", {})
    docker = report.get("docker", {})
    vm = report.get("virtual_machines", {})
    system = report.get("system", {})
    summary = report.get("summary", {})

    archive_roots = plan.get("archive_roots", [])
    if not isinstance(archive_roots, list):
        archive_roots = []

    dpkg_rows = []
    for item in packages.get("dpkg", []) if isinstance(packages.get("dpkg", []), list) else []:
        if not isinstance(item, dict):
            continue
        dpkg_rows.append({
            "name": str(item.get("name", "")),
            "version": str(item.get("version", "")),
            "installed_size_bytes": int(item.get("installed_size_bytes", 0) or 0),
        })
    dpkg_by_name = {item["name"].split(":", 1)[0]: item for item in dpkg_rows}
    apt_manual = _rows(packages.get("apt_manual", []))
    apt_manual_details = []
    for name in apt_manual:
        key = name.split(":", 1)[0]
        item = dpkg_by_name.get(key)
        if item:
            apt_manual_details.append({
                "name": name,
                "version": item["version"],
                "installed_size_bytes": item["installed_size_bytes"],
            })
        else:
            apt_manual_details.append({"name": name, "version": "", "installed_size_bytes": 0})

    flatpak_rows = []
    for row in _rows(packages.get("flatpak", [])):
        parts = row.split("\t")
        # Seven columns are requested by current inventories; the fallback
        # also understands legacy three-column rows from older reports.
        if len(parts) >= 7:
            flatpak_rows.append({
                "application_id": parts[0],
                "version": parts[1],
                "branch": parts[2],
                "architecture": parts[3],
                "origin": parts[4],
                "installation": parts[5],
                "ref": parts[6],
            })
        else:
            flatpak_rows.append({
                "application_id": parts[0] if len(parts) > 0 else "",
                "version": "",
                "branch": "",
                "architecture": "",
                "origin": parts[1] if len(parts) > 1 else "",
                "installation": parts[2] if len(parts) > 2 else "",
                "ref": "",
            })

    docker_images = []
    for row in _rows(docker.get("images", [])):
        parts = row.split("\t")
        docker_images.append({
            "reference": parts[0] if len(parts) > 0 else "",
            "reported_size": parts[1] if len(parts) > 1 else "",
            "image_id": parts[2] if len(parts) > 2 else "",
        })

    docker_containers = []
    for item in docker.get("container_inspect", []) if isinstance(docker, dict) else []:
        if not isinstance(item, dict):
            continue
        config = item.get("Config") if isinstance(item.get("Config"), dict) else {}
        state = item.get("State") if isinstance(item.get("State"), dict) else {}
        host = item.get("HostConfig") if isinstance(item.get("HostConfig"), dict) else {}
        restart = host.get("RestartPolicy") if isinstance(host.get("RestartPolicy"), dict) else {}
        mounts = []
        for mount in item.get("Mounts", []) if isinstance(item.get("Mounts"), list) else []:
            if not isinstance(mount, dict):
                continue
            mounts.append({
                "type": str(mount.get("Type", "")),
                "name": str(mount.get("Name", "")),
                "source": str(mount.get("Source", "")),
                "destination": str(mount.get("Destination", "")),
                "read_write": bool(mount.get("RW", False)),
            })
        # Deliberately omit Config.Env, Config.Cmd, Entrypoint, labels,
        # credentials, secrets and the raw inspect object.
        docker_containers.append({
            "name": str(item.get("Name", "")).lstrip("/"),
            "image": str(config.get("Image", "")),
            "state": str(state.get("Status", "")),
            "restart_policy": str(restart.get("Name", "")),
            "mounts": mounts,
        })

    docker_volumes = []
    for item in docker.get("volume_inspect", []) if isinstance(docker, dict) else []:
        if not isinstance(item, dict):
            continue
        docker_volumes.append({
            "name": str(item.get("Name", "")),
            "driver": str(item.get("Driver", "")),
            "mountpoint": str(item.get("Mountpoint", "")),
        })

    pipx_details = []
    pipx_data = packages.get("pipx", {})
    if isinstance(pipx_data, dict):
        for package_name, details in sorted(pipx_data.items()):
            metadata = details.get("metadata", {}) if isinstance(details, dict) else {}
            main_package = metadata.get("main_package", {}) if isinstance(metadata, dict) else {}
            pipx_details.append({
                "name": str(package_name),
                "version": str(main_package.get("package_version", "")) if isinstance(main_package, dict) else "",
                "python_version": str(metadata.get("python_version", "")) if isinstance(metadata, dict) else "",
            })

    vm_disks = []
    for item in vm.get("disk_files", []) if isinstance(vm, dict) else []:
        if not isinstance(item, dict):
            continue
        vm_disks.append({"guest": str(item.get("guest", "")),
                         "source_path": str(item.get("path", ""))})

    config_locations = []
    for item in report.get("configuration_locations", []):
        if isinstance(item, dict):
            config_locations.append({
                "path": str(item.get("path", "")),
                "exists": bool(item.get("exists", False)),
                "type": str(item.get("type", "")),
            })

    system_references = []
    for item in report.get("system_reference_files", []):
        if not isinstance(item, dict):
            continue
        path = str(item.get("path", ""))
        if Path(path).name in {"shadow", "gshadow", "machine-id"}:
            continue
        system_references.append({
            "source_path": path,
            "size_bytes": int(item.get("bytes", 0) or 0),
            "readable_at_scan": bool(item.get("readable", False)),
        })

    source_home = str(report.get("source_home", ""))
    if not source_home:
        source_home = str(Path.home())
    profile=report.get("system_profile",{})
    if not isinstance(profile,dict):
        profile={}
    software=report.get("software_catalog",{})
    if not isinstance(software,dict):
        software={}
    migration_options=report.get("migration_options",{})
    if not isinstance(migration_options,dict):
        migration_options={}
    data_roots=[
        {
            **{key:item.get(key,"") for key in
               ("source_path","archive_path","category","files","bytes")},
            "unreadable":int(item.get("unreadable",0) or 0),
            "measurement_complete":int(item.get("unreadable",0) or 0)==0,
            **({"linked_from":str(item["linked_from"])} if item.get("linked_from") else {}),
        }
        for item in archive_roots if isinstance(item,dict)
    ]
    apt=packages.get("apt_profile")
    if not isinstance(apt,dict):
        apt={}
    not_included=[item for item in report.get("not_included",[]) if isinstance(item,dict)]
    portable_profile={
        key:profile.get(key,{})
        for key in ("source","session","locale","time","desktop_settings",
                    "theme_assets","wallpaper_assets","services",
                    "system_configuration_policy")
        if key in profile
    }
    software_items=[
        {key:item.get(key,"") for key in
         ("name","installer_kind","source","current_version","target_path",
          "repository","repository_evidence","repository_candidate","official_website","latest_version",
          "latest_release_date","latest_release_url","download_assets","status",
          "reinstall_recommendation","local_copy_required","confidence","update_scout")}
        for item in software.get("items",[]) if isinstance(item,dict)
    ]
    result = {
        "schema_version": 3,
        "catalog_level": "full",
        "migration_strategy": "rebuild-and-selective-data-transfer",
        "migration_options": {
            key:bool(migration_options.get(key,False))
            for key in ("personal_data","other_home","theme_assets","local_applications",
                        "include_downloads","system_config","docker_images","vm_disks",
                        "waydroid_data")
        },
        "data_roots": data_roots,
        "package_files": PACKAGE_FILES,
        "system_profile": portable_profile,
        "software": {
            "schema_version":int(software.get("schema_version",1) or 1),
            "counts_by_installer":software.get("counts_by_installer",{}),
            "requires_manual_review":software.get("requires_manual_review",[]),
            "items":software_items,
            "python_global_reference":software.get("python_global_reference",[]),
            "python_global_policy":software.get("python_global_policy",""),
            "mint_update_scout":software.get("mint_update_scout",{
                "available":False,"read_only":True,"records_count":0,"matched_items":0,
                "records":[],"policy":"No readable Scout database at the time of the inventory."
            }),
            "discovery_policy":software.get("discovery_policy",""),
        },
        "catalog_note": (
            "Inventory of the software, system profiles and archived data paths. "
            "The system and the programs are rebuilt; only the data_roots "
            "have physical content in the archive. This catalogue contains neither "
            "the content of the personal files nor the values of secrets."
        ),
        "source": {
            "distribution": str(system.get("distribution", "")),
            "version": str(system.get("version", "")),
            "codename": str(system.get("codename", "")),
            "kernel": str(system.get("kernel", "")),
            "architecture": str(system.get("architecture", "")),
            "hostname": str(system.get("hostname", "")),
            "wine_version": _rows(system.get("wine_version", [])),
            "home_path": source_home,
            "home_archive_path": str(plan.get("home_archive_path", "")),
            "home_archived_as_a_whole": False,
        },
        "archive": {
            "encrypted": False,
            "source_files": int(plan.get("files", 0) or 0),
            "source_bytes": int(plan.get("bytes", 0) or 0),
            "roots": archive_roots,
            "root_measurement_note": (
                "The numbers for each root come from the inventory scan, made without privileges. "
                "A root marked unreadable may nevertheless contain items added "
                "by the privileged archive; check COPY_WARNINGS.json after the creation."
            ),
            "not_included_count": len(not_included),
            "not_included_bytes": sum(int(item.get("bytes") or 0) for item in not_included),
            "exclusion_note": (
                "Nothing is set aside because of a mere name: each item left out is a cache, a "
                "folder made again by a program or an unticked category. The complete list, with the "
                "path, the size and the reason, is in NOT-INCLUDED.md."
            ),
        },
        "summary": summary if isinstance(summary, dict) else {},
        "packages": {
            "dpkg_installed": dpkg_rows,
            "dpkg_installed_count": len(dpkg_rows),
            "apt_manual": apt_manual,
            "apt_manual_details": apt_manual_details,
            "apt_added": apt.get("added", []),
            "apt_local_debs": apt.get("local_debs", []),
            "apt_kernels": apt.get("kernels", []),
            "apt_holds": apt.get("holds", []),
            "apt_foreign_architectures": apt.get("foreign_architectures", []),
            "apt_base_source": apt.get("base_source", ""),
            "flatpak_remotes": [apt_profile.mask_credentials(row)
                                for row in _rows(packages.get("flatpak_remotes", []))],
            "flatpak": flatpak_rows,
            "snap": _rows(packages.get("snap", [])),
            "pipx": sorted(str(x) for x in (packages.get("pipx", {}) or {}).keys()),
            "pipx_details": pipx_details,
            "pip_global": _rows(packages.get("pip_global", [])),
            "npm_global": _rows(packages.get("npm_global", [])),
            "cargo": _rows(packages.get("cargo", [])),
            "vscode": _rows(packages.get("vscode", [])),
            "ollama": _rows(packages.get("ollama", [])),
            "ollama_models": ollama_model_records(packages),
            "ollama_source": str(packages.get("ollama_source", "")),
        },
        "docker": {
            "available": bool(docker.get("available", False)),
            "images": docker_images,
            "containers": docker_containers,
            "volumes": docker_volumes,
            "networks": _rows(docker.get("networks", [])),
        },
        "virtual_machines": {
            "available": bool(vm.get("available", False)),
            "guests": _rows(vm.get("guests", [])),
            "pools": _rows(vm.get("pools", [])),
            "file_backed_disks": vm_disks,
            "firmware_files": [
                {key: str(item.get(key, "")) for key in ("guest", "path", "kind", "template")}
                for item in vm.get("firmware_files", []) if isinstance(item, dict)
            ],
            "tpm_state_dirs": [
                {key: str(item.get(key, "")) for key in ("guest", "uuid", "path", "backend", "version")}
                for item in vm.get("tpm_state_dirs", []) if isinstance(item, dict)
            ],
            "backing_files": [
                {key: str(item.get(key, "")) for key in ("guest", "path", "source_disk", "detected_by")}
                for item in vm.get("backing_files", []) if isinstance(item, dict)
            ],
            "backing_chain_checks": [
                {key: item.get(key) for key in ("guest", "disk_path", "verified", "status", "backing_files", "backing_references", "method", "error")}
                for item in vm.get("backing_chain_checks", []) if isinstance(item, dict)
            ],
            "storage": [
                {"guest": str(item.get("guest", "")),
                 "block_devices": str(item.get("block_devices", ""))}
                for item in (vm.get("storage", []) if isinstance(vm.get("storage", []), list) else [])
                if isinstance(item, dict)
            ],
            # Partitions, network disks: named here because the archive does not hold them.
            "uncopied_disks": [
                {key: str(item.get(key, "")) for key in ("guest", "target", "type", "source")}
                for item in vm.get("uncopied_disks", []) if isinstance(item, dict)
            ],
            "connection": str(vm.get("connection", "")),
            "warnings": _rows(vm.get("warnings", [])),
        },
        "services": {
            "enabled": _rows(system.get("services_enabled", [])),
            "running": _rows(system.get("services_running", [])),
            "timers": _rows(system.get("systemd_timers", [])),
            "user_enabled": _rows(system.get("user_services", [])),
            "masked": _rows(system.get("services_masked", [])),
        },
        "account": {
            "groups": _rows(system.get("groups", [])),
            "crontab_lines": len([row for row in _rows(system.get("user_crontab", []))
                                  if not row.lstrip().startswith("#")]),
        },
        "desktop_launchers": [
            {"name": str(item.get("name", "")), "desktop_file": str(item.get("path", ""))}
            for item in report.get("desktop_launchers", [])
            if isinstance(item, dict)
        ],
        "local_executables": [
            {"name": Path(str(path)).name, "source_path": str(path)}
            for path in _rows(report.get("local_executables", []))
        ],
        "configuration_locations": config_locations,
        "system_reference_files": system_references,
        "coverage": report.get("coverage", {}),
        # Lists that are empty because the question failed, not because nothing was installed.
        "inventory_failures": [
            {key: str(item.get(key, "")) for key in ("what", "tool", "error")}
            for item in report.get("inventory_failures", []) if isinstance(item, dict)
        ],
        "warnings": _rows(report.get("warnings", [])) + _rows(plan.get("warnings", [])),
        "privacy": {
            "sensitive_payloads_may_be_present": True,
            "catalog_contains_secret_values": False,
            "docker_environment_values_included": True,
            "docker_environment_variable_names_included": True,
            "raw_container_inspect_included": True,
            "docker_container_inspect_redacted": False,
            "docker_network_inspect_included": True,
            "docker_volume_inspect_full_included": True,
            "reproducibility_over_confidentiality": True,
            "private_file_contents_included": False,
        },
    }
    return result


def catalog_markdown(catalog: dict[str, Any]) -> str:
    source = catalog.get("source", {})
    archive = catalog.get("archive", {})
    rows = archive.get("roots", [])
    lines = [
        "# Restore catalogue — Mint Migration Manager",
        "",
        f"- Catalogue level: {catalog.get('catalog_level', 'unknown')}",
        f"- Source system: {source.get('distribution', 'unknown')} "
        f"{source.get('version', '')} — {source.get('architecture', 'unknown architecture')}",
        f"- Source kernel: {source.get('kernel', 'unknown')}",
        f"- Source Wine: {'; '.join(source.get('wine_version', [])) or 'not detected'}",
        f"- Source host name: {source.get('hostname', 'unknown')}",
        f"- Source home folder: {source.get('home_path', '')}",
        "- Home folder in the archive: divided into roots, see the table below",
        f"- Declared source size: {int(archive.get('source_bytes', 0)):,} bytes",
        f"- Declared source files: {int(archive.get('source_files', 0)):,}",
        f"- Note on the measurement: {archive.get('root_measurement_note', 'unknown')}",
        "- Encryption: no (plain content)",
        "",
        "## What is not in the package",
        "",
        f"- Items left out: {archive.get('not_included_count', 0)}.",
        f"- {archive.get('exclusion_note', '')}",
        "",
        *(["## Incomplete inventory", "",
           "Questions without an answer on the old computer: the lists concerned are empty or partial.",
           ""] + [f"- {item['what']} ({item['tool']}): {item['error']}" for item in catalog["inventory_failures"]]
          + [""] if catalog.get("inventory_failures") else []),
        "## Migration strategy",
        "",
        "- Reconstruction, not cloning: the software is installed again and the desktop settings are applied again selectively.",
        "- The home folder is taken whole, divided into roots, except what NOT-INCLUDED.md names.",
        "- /usr, /opt, /var, DPKG, Flatpak and Snap are not copied. The added or modified files of /etc "
        "are given as a reference in migration/system-config/, never to be copied back as a whole.",
        "- The Docker, VM, Waydroid and Downloads options are explicit; the state really selected is given in migration_options. The interface may tick them beforehand.",
        "- The desktop is exported as Dconf text; the clock and the locale are structured settings.",
        "",
        "## Archived roots and their places",
        "",
        "| Source root | Path in the archive | Category | Measured files | Measured size | Unreadable | Measurement |",
        "|---|---|---|---:|---:|---:|---|",
    ]
    for item in rows:
        linked = f" (link from {item['linked_from']})" if item.get("linked_from") else ""
        lines.append(
            f"| {item.get('source_path', '')}{linked} | {item.get('archive_path', '')} | "
            f"{item.get('category', '')} | {int(item.get('files', 0))} | "
            f"{int(item.get('bytes', 0)):,} | {int(item.get('unreadable', 0))} | "
            f"{'complete' if item.get('measurement_complete', True) else 'partial — check in the TAR'} |"
        )
    lines.extend([
        "",
        "Note: files/bytes are measured without privileges. A root with a zero counter and unreadable > 0 is not necessarily empty; check backup_plan and the TAR check before concluding that something is missing.",
        "",
    ])
    package = catalog.get("packages", {})
    lines.extend(["", "## Software inventory", ""])
    for label, key in (
        ("DPKG packages installed, with their version", "dpkg_installed"),
        ("APT packages marked as manual", "apt_manual_details"),
        ("— of which software you added", "apt_added"),
        ("— of which installed from a .deb without a repository", "apt_local_debs"),
        ("Kernel packages, not to be installed again", "apt_kernels"),
        ("Flatpak applications", "flatpak"),
        ("Snap packages", "snap"), ("pipx environments", "pipx_details"),
        ("Global Python packages", "pip_global"), ("Global npm packages", "npm_global"),
        ("Cargo tools", "cargo"), ("VS Code extensions", "vscode"),
        ("Ollama models (to be downloaded again)", "ollama_models"),
    ):
        values = package.get(key, [])
        lines.append(f"- {label}: {len(values)}")
    if package.get("apt_added"):
        lines.extend(["", "### Software you added (APT) — the list to install again", "",
                      f"Base of the distribution set aside according to: {package.get('apt_base_source', '')}. "
                      "The complete list of the manual packages stays in migration/packages/apt-manual.txt.", "",
                      "| Package | Installed version | Origin |", "|---|---|---|"])
        for item in package["apt_added"]:
            origin = item.get("origin") or (
                "local .deb file, without a repository" if item.get("local_deb") else "not identified")
            lines.append(f"| {item.get('name', '')} | {item.get('version', '')} | {origin} |")
    else:
        lines.extend(["", "### Manual APT packages — name and source version", "",
                      "| Package | Installed version |", "|---|---|"])
        for item in package.get("apt_manual_details", []):
            lines.append(f"| {item.get('name', '')} | {item.get('version', '')} |")
    lines.extend(["", "### Flatpak applications — identifier, version and origin", "",
                  "| Application | Version | Branch | Architecture | Origin | Installation |",
                  "|---|---|---|---|---|---|"])
    for item in package.get("flatpak", []):
        lines.append(
            f"| {item.get('application_id', '')} | {item.get('version', '')} | "
            f"{item.get('branch', '')} | {item.get('architecture', '')} | "
            f"{item.get('origin', '')} | {item.get('installation', '')} |"
        )
    if package.get("flatpak_remotes"):
        lines.extend(["", "Flatpak repositories (name, address, options):", ""])
        lines.extend("- " + " — ".join(field for field in row.split("\t") if field)
                     for row in package["flatpak_remotes"])
    if package.get("ollama_models"):
        lines.extend(["", "### Ollama models — to be downloaded again (ollama pull)", "",
                      "List in migration/packages/ollama.txt; source: "
                      + (package.get("ollama_source") or "Ollama server") + ".", "",
                      "| Model | Size | Identifier | Digest | Same weights as | Modelfile kept |",
                      "|---|---:|---|---|---|---|"])
        for item in package["ollama_models"]:
            lines.append(
                f"| {item['name']} | {human_size(item.get('bytes'))} | {item.get('id') or '—'} | "
                f"{item.get('digest') or '—'} | {', '.join(item.get('same_weights_as') or []) or '—'} | "
                f"{'yes' if item.get('modelfile_kept') else 'no'} |")
    software=catalog.get("software",{})
    lines.extend(["","## Software and where to install it again from","",
                  f"- Applications listed: {len(software.get('items',[]))}",
                  f"- Items that need a manual check: {len(software.get('requires_manual_review',[]))}",
                  f"- Global Python references (not installed again as a whole): {len(software.get('python_global_reference',[]))}",
                  f"- Update Scout: {software.get('mint_update_scout',{}).get('matched_items',0)} programs matched, {software.get('mint_update_scout',{}).get('records_count',0)} observations read in read-only mode",
                  "","| Software | Installation | Local version | Upstream version | Scout (installed / available) | Status | Official source |",
                  "|---|---|---|---|---|---|---|"])
    for item in software.get("items",[]):
        source=item.get("latest_release_url") or item.get("official_website") or item.get("repository") or ""
        scout_item=item.get("update_scout",{})
        scout_versions=(
            str(scout_item.get("installed_version") or "—") + " / "
            + str(scout_item.get("available_version") or "—")
        ) if scout_item else "—"
        lines.append(
            f"| {item.get('name','')} | {item.get('installer_kind','')} | "
            f"{item.get('current_version','')} | {item.get('latest_version','')} | "
            f"{scout_versions} | {item.get('status','')} | {source} |"
        )
    python_refs = software.get("python_global_reference", [])
    if python_refs:
        lines.extend(["", "### Global Python references — for diagnosis only", "",
                      str(software.get("python_global_policy", "")), "",
                      "| Distribution | Version | Provenance | Handling |",
                      "|---|---|---|---|"])
        for item in python_refs:
            lines.append(
                f"| {item.get('name','')} | {item.get('version','')} | "
                f"{item.get('provenance','not established')} | "
                f"{item.get('reinstall_policy','do not install again as a whole')} |"
            )
    scout = software.get("mint_update_scout", {})
    lines.extend(["", "### Corroboration from Update Scout", "",
                  f"- Database available: {'yes' if scout.get('available') else 'no'}; read-only access.",
                  f"- Observations: {scout.get('records_count',0)}; catalogue items matched: {scout.get('matched_items',0)}.",
                  *[f"- {item.get('what','')}: {item.get('where','')}; version {item.get('installed_version') or 'unknown'}"
                    + (f", available {item['available_version']}" if item.get("available_version") else "") + "."
                    for item in scout.get("known_elsewhere") or [] if isinstance(item, dict)],
                  *(["- Followed by Scout, but missing from this list (to be checked): "
                     + ", ".join(scout["unknown_to_catalog"]) + "."] if scout.get("unknown_to_catalog") else []),
                  "- The Scout versions are historical observations, not a proof of compatibility or of installation on the target.",
                  ""])
    docker = catalog.get("docker", {})
    vm = catalog.get("virtual_machines", {})
    lines.extend([
        "",
        "## Specialised data",
        "",
        f"- Docker: {len(docker.get('images', []))} image references, "
        f"{len(docker.get('containers', []))} containers, {len(docker.get('volumes', []))} volumes.",
        f"- Virtual machines: {len(vm.get('guests', []))} guests, "
        f"{len(vm.get('pools', []))} pools, {len(vm.get('file_backed_disks', []))} file-backed disks, "
        f"{len(vm.get('firmware_files', []))} NVRAM files, "
        f"{len(vm.get('tpm_state_dirs', []))} TPM states, {len(vm.get('backing_files', []))} backing files, "
        f"{sum(1 for item in vm.get('backing_chain_checks', []) if item.get('verified'))}/"
        f"{len(vm.get('backing_chain_checks', []))} QCOW2 chains checked.",
        f"- systemd services enabled/running/timers: {len(catalog.get('services', {}).get('enabled', []))}/"
        f"{len(catalog.get('services', {}).get('running', []))}/{len(catalog.get('services', {}).get('timers', []))}.",
        f"- Desktop launchers: {len(catalog.get('desktop_launchers', []))}.",
        f"- Local executables: {len(catalog.get('local_executables', []))}.",
        f"- Configuration locations listed: {len(catalog.get('configuration_locations', []))}.",
        f"- System reference files: {len(catalog.get('system_reference_files', []))}.",
        "",
        "## Warnings and confidentiality",
        "",
        "- The catalogue describes paths and inventories; it does not contain the files themselves.",
        "- Unencrypted package, made for reproducibility: the complete Docker inspections, including Config.Env, labels, options and network/volume settings, are kept in migration/docker/*.json. They may contain connection information; do not share the package and do not copy these values into the conversation or the logs.",
        "- Never display personal contents or environment variables in the conversation.",
        "- All the data categories are selected by default; the user can untick each line individually.",
        "- The other mounted disks and shares are not read: NOT-INCLUDED.md names them.",
        "- The source paths are those of the old computer; they must be compared with the paths of the target PC before any copy.",
        "",
        "## Use by the assistant",
        "",
        "1. Read this catalogue and RESTORE-GUIDE.md.",
        "2. Use RESTORE-CATALOG.json for the exact places and the installation lists.",
        "3. Read the detailed manifests only through filtered fields, without displaying secrets.",
        "4. Compare each source path with the target destination before copying.",
        "",
    ])
    return "\n".join(lines)



def build_legacy_restore_catalog(summary: dict[str, Any], archive_name: str) -> dict[str, Any]:
    """Describe an older package without inventing missing source-root metadata."""
    return {
        "schema_version": 1,
        "catalog_level": "summary-only",
        "catalog_note": (
            "This package is older than the detailed catalogue. The complete source "
            "information is in migration/manifest.json inside the TAR; "
            "the archive/source roots are not computed beforehand in this file."
        ),
        "source": {},
        "archive": {
            "filename": archive_name,
            "encrypted": bool(summary.get("encrypted", False)),
            "source_files": int(summary.get("source_files", 0) or 0),
            "source_bytes": int(summary.get("source_size", 0) or 0),
            "archive_bytes": int(summary.get("archive_size", 0) or 0),
            "sha256": str(summary.get("sha256", "")),
            "roots": [],
        },
        "packages": {},
        "docker": {},
        "virtual_machines": {},
        "configuration_locations": [],
        "system_reference_files": [],
        "coverage": {},
        "warnings": [
            "Detailed catalogue not available for this old version.",
            "Do not assume that a source root is present without reading the metadata of the archive.",
        ],
        "privacy": {
            "sensitive_payloads_may_be_present": True,
            "catalog_contains_secret_values": False,
            "docker_environment_values_included": False,
            "raw_container_inspect_included": False,
            "private_file_contents_included": False,
        },
    }


def legacy_catalog_markdown(catalog: dict[str, Any]) -> str:
    archive = catalog.get("archive", {})
    return "\n".join([
        "# Restore catalogue — older package",
        "",
        "- **Level:** summary only (package older than the detailed catalogue).",
        f"- **Archive:** {archive.get('filename', '')}",
        f"- **Declared source files:** {archive.get('source_files', 0)}",
        f"- **Declared source size:** {archive.get('source_bytes', 0)} bytes",
        f"- **Compressed size:** {archive.get('archive_bytes', 0)} bytes",
        f"- **SHA-256:** {archive.get('sha256', '')}",
        "- **Encryption:** no",
        "",
        "## Important for the assistant",
        "",
        "This package does not have the detailed catalogue of the source roots.",
        "After the extraction, look at the metadata, then at the Docker inspect files",
        "locally if the reconstruction requires it. They may contain Config.Env",
        "and connection information; never copy their values into",
        "the conversation or the logs.",
        "",
        "## Confidentiality",
        "",
        "The archive may contain profiles, keys, cookies and configurations in plain form.",
        "The catalogue contains no private content and no secret value.",
        "",
    ])
