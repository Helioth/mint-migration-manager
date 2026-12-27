"""A real, small package for the tests: real inventory cache, real root helper protocol, real archive.

Nothing runs as root and nothing outside the temporary folders is read: the helper is started without
pkexec, with its “am I root” answer replaced, and Docker and libvirt answers come from the test.
"""
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import engine

ROOT = Path(__file__).resolve().parents[1]
HELPER = """
import sys
sys.path.insert(0, sys.argv[1])
import privileged_archive
privileged_archive.os.geteuid = lambda: 0
sys.exit(privileged_archive.run_session())
"""
REAL_COMMAND = engine.command


def start_helper(_callback=None):
    helper = subprocess.Popen([sys.executable, "-B", "-c", HELPER, str(ROOT)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    assert helper.stdout.readline() == "READY\n"
    return helper


def report(docker=None, vm=None, failures=()):
    empty = {"available": False, "guests": [], "pools": [], "storage": [], "warnings": [], "domain_xml": [],
             "pool_xml": [], "disk_files": []}
    nothing = {"available": False, "containers": [], "images": [], "volumes": [], "networks": [],
               "container_inspect": [], "volume_inspect": [], "network_inspect": [], "warnings": []}
    return {
        "version": engine.APP_VERSION, "timestamp": "2026-12-25T00:00:00+01:00", "duration_seconds": 0.1,
        "system": {"distribution": "test", "snap": []}, "summary": {},
        "packages": {"dpkg": [], "apt_manual": [], "flatpak": [], "pipx": {}, "pip_global": [], "npm_global": [],
                     "cargo": [], "vscode": [], "ollama": [], "snap": []},
        "docker": {**nothing, **(docker or {})}, "virtual_machines": {**empty, **(vm or {})},
        "system_profile": {"schema_version": 1, "_dconf_exports": {}},
        "software_catalog": {"schema_version": 1, "items": [], "counts_by_installer": {},
                             "requires_manual_review": [], "discovery_policy": "test"},
        "desktop_launchers": [], "local_executables": [], "system_reference_files": [],
        "configuration_locations": [], "coverage": {}, "warnings": [], "inventory_failures": list(failures)}


def inventory(sources, a_report, category="personal_data"):
    """The cache of an analysis of these folders or files."""
    entries, sizes = [], {}
    for source in map(Path, sources):
        for path in ([source] if source.is_file() else sorted(source.rglob("*")) if source.is_dir() else []):
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                sizes[(info.st_dev, info.st_ino)] = info.st_size
                entries.append((str(path), (info.st_dev, info.st_ino), info.st_size, frozenset({category})))
    keys = engine.MIGRATION_OPTION_ORDER
    return {
        "entries": entries, "inode_sizes": sizes,
        "root_groups": {key: [str(source) for source in sources] if key == category else [] for key in keys},
        "root_is_dir": {str(source): not Path(source).is_file() for source in sources},
        "unreadable": {key: 0 for key in keys}, "extra_bytes": {key: 0 for key in keys},
        "extra_files": {key: 0 for key in keys},
        "docker_estimate": {"images_bytes": 0, "images_count": 0, "volumes_bytes": 0, "volumes_count": 0,
                            "volume_details": [], "bind_details": []},
        "docker_meta": a_report["docker"], "vm_meta": a_report["virtual_machines"],
        "software_catalog": a_report["software_catalog"], "system_profile": a_report["system_profile"]}


def answers(table, log=None):
    """engine.command replaced for docker and virsh only; any other command is the real one."""
    def run(args, timeout=60, binary=False):
        args = [str(item) for item in args]
        if args[0] not in ("docker", "virsh"):
            return REAL_COMMAND(args, timeout, binary)
        if log is not None:
            log.append(args)
        for start, answer in table.items():
            if args[:len(start)] == list(start):
                return answer(args) if callable(answer) else answer
        return 0, "", ""
    return run


def create(sources, destination, *, docker=None, vm=None, failures=(), table=None, log=None, options=None,
           category="personal_data", cache=None, control=None, patches=(), callback=None):
    a_report = report(docker, vm, failures)
    cache = cache or inventory(sources, a_report, category)
    chosen = {"compression_profile": "standard", "personal_data": True, "system_config": False, **(options or {})}
    with ExitStack() as stack:
        for patcher in (mock.patch.object(engine, "filesystem_type", return_value="ext4"),
                        mock.patch.object(engine, "start_privileged_archive_session", side_effect=start_helper),
                        mock.patch.object(engine, "command", side_effect=answers(table or {}, log)), *patches):
            stack.enter_context(patcher)
        return engine.create_backup(destination, chosen, callback, precomputed_report=a_report,
                                    migration_inventory=cache, control=control)
