"""The ChatGPT launcher after a failure and the Desktop Commander agent script.

A failed or interrupted preparation never leaves an undetected partial folder. The same run
removes its own extraction, read-only folders included, and says so; a later run finds a partial
folder and offers to delete it (after a “yes”) or to use a new folder, never to resume into it.
No download is piped into a shell. Node.js comes from nodejs.org, checked against
SHASUMS256.txt, and Desktop Commander from npm at a version shown first; each install waits for
a “yes”. Any failure keeps the agent's terminal open with an explanation.
A launcher is “still running” only if its number, boot and start time all match;
the decoy launcher leaves no process behind; Desktop Commander is the resolved “latest”,
shown next to the old computer's version, and npm view gives up quickly; curl
refuses a redirect away from https.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

import restore_package_tools

STAMP = "20261208-230000"
PREFIX = f"Mint-Restore-ChatGPT-{STAMP}-"


def make_writable(top: Path) -> None:
    for folder, names, _files in os.walk(top):
        for name in names:
            path = Path(folder) / name
            if not path.is_symlink():
                path.chmod(0o755)


def write_script(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


class Package:
    """A small package made the way the engine lays it out, plus fake desktop programs."""

    def __init__(self, root: Path, read_only_folder: bool = True, failing_copy: str = ""):
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        package = root / "package"
        info = package / "RESTORE-INFO"
        info.mkdir(parents=True)
        stage = root / "source-stage"
        (stage / "migration").mkdir(parents=True)
        (stage / "migration" / "manifest.json").write_text('{"source":"test"}')
        (stage / "migration" / "data-roots.json").write_text("[]\n")
        (stage / "migration" / "restore.sh").write_text("#!/bin/sh\nexit 0\n")
        if read_only_folder:
            locked = stage / "home" / "alice" / "rodir"
            locked.mkdir(parents=True)
            (locked / "in.txt").write_text("data\n")
            locked.chmod(0o555)
        archive = package / "mint-migration.tar.zst"
        members = ["migration", "home"] if read_only_folder else ["migration"]
        made = subprocess.run(["tar", "--zstd", "-cf", str(archive), "-C", str(stage), *members],
                              capture_output=True, text=True)
        make_writable(stage)
        assert made.returncode == 0, made.stderr
        (info / "manifest-summary.json").write_text(json.dumps({"source_size": 100}))
        (info / "COPY_WARNINGS.json").write_text("[]")
        (info / "README.txt").write_text("test package")
        (info / "NOT-INCLUDED.md").write_text("# list")
        (info / "RESTORE-GUIDE.md").write_text(restore_package_tools.guide_file())
        (info / "CHATGPT-RESTORE-PROMPT.md").write_text(restore_package_tools.prompt_file())
        (info / "RESTORE-PREFLIGHT.py").write_text(
            Path(restore_package_tools.__file__).with_name("restore_preflight.py").read_text())
        (info / "RESTORE-CATALOG.json").write_text('{"catalog_level":"full"}')
        (info / "RESTORE-CATALOG.md").write_text("# Test catalog")
        (info / "SOFTWARE-CATALOG.md").write_text("# Test software")
        (info / "DESKTOP-COMMANDER-SETUP.md").write_text(
            restore_package_tools.restore_assistant.desktop_commander_setup_guide())
        (info / "DESKTOP-COMMANDER-SETUP-PROMPT.md").write_text(
            restore_package_tools.restore_assistant.desktop_commander_setup_prompt())
        (info / "DESKTOP-COMMANDER-SOURCE.json").write_text(json.dumps(
            {"desktop_commander_version": "0.3.7", "node_version": "24.11.1", "node_minimum": "22.12.0"}))
        (package / "RESTORE.sh").write_text("#!/bin/sh\nexit 0\n")
        self.launcher = write_script(info / "RESTORE-CHATGPT.sh",
                                     restore_package_tools.chatgpt_script(archive.name, STAMP))
        archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
        (info / "SHA256SUMS.txt").write_text(
            restore_package_tools.package_checksums(package, archive.name, archive_hash))
        fake = root / "fake-bin"
        fake.mkdir()
        write_script(fake / "pgrep", "#!/bin/sh\nexit 1\n")
        write_script(fake / "gnome-terminal", "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$LOGS/terminal.log\"\n")
        write_script(fake / "wl-copy", "#!/bin/sh\ncat > \"$LOGS/clipboard.txt\"\n")
        write_script(fake / "xdg-open", "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$LOGS/browser.log\"\n")
        # Any download by the launcher itself would be logged here.
        write_script(fake / "curl", "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$LOGS/curl.log\"\nexit 6\n")
        if failing_copy:
            # Stands in for an I/O error after the extraction.
            write_script(fake / "cp", "#!/bin/sh\nfor a; do case \"$a\" in */" + failing_copy +
                         ") echo \"cp: input/output error\" >&2; exit 1;; esac; done\nexec /bin/cp \"$@\"\n")
        self.logs = root / "logs"
        self.logs.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "LOGS": str(self.logs),
                    "PATH": str(fake) + os.pathsep + os.environ.get("PATH", "")}

    def run(self, answers: str, prefix: tuple = ()) -> subprocess.CompletedProcess:
        return subprocess.run([*prefix, "bash", str(self.launcher)], input=answers, text=True, capture_output=True,
                              check=False, env=self.env, timeout=120)

    def folders(self) -> list[Path]:
        return sorted(self.root.glob(PREFIX + "*"))

    def partial(self, name: str, marker: str | None = "pid=0\n") -> Path:
        """A folder left by a preparation stopped dead (power cut, SIGKILL)."""
        folder = self.root / (PREFIX + name)
        locked = folder / "home" / "alice" / "rodir"
        locked.mkdir(parents=True)
        (locked / "in.txt").write_text("x")
        locked.chmod(0o555)
        if marker is not None:
            (folder / ".mint-restore-in-progress").write_text(marker)
        return folder


def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def start_time(pid: int) -> str:
    """Field 22 of /proc/PID/stat, as the launcher reads it."""
    return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]


def start_decoy_launcher() -> subprocess.Popen:
    """A process named like a running launcher. exec makes the sleep itself carry the pid, in its
    own session and with no inherited output, so killing it leaves nothing behind."""
    return subprocess.Popen(["bash", "-c", "exec -a RESTORE-CHATGPT.sh sleep 30"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def stop_decoy(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=10)


def bwrap_pid_namespace_works() -> bool:
    if not shutil.which("bwrap"):
        return False
    probe = subprocess.run(["bwrap", "--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "sh", "-c", "echo $$"],
                           capture_output=True, text=True, check=False, timeout=30)
    return probe.returncode == 0 and probe.stdout.strip() == "2"


def complete(folder: Path) -> bool:
    return (folder / "RESTORE-ASSISTANT-INFO" / "CHATGPT-RESTORE-PROMPT.md").is_file() and \
        not (folder / ".mint-restore-in-progress").exists()


class LauncherRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mint-mm-r1-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        make_writable(self.root)
        self.temp.cleanup()

    def test_a_failure_after_extraction_removes_this_runs_folder_even_with_read_only_folders(self):
        package = Package(self.root, failing_copy="RESTORE-GUIDE.md")
        result = package.run(f"{self.root}\n\n\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(package.folders(), [], result.stderr)
        self.assertIn("the extraction folder created by this run was deleted", result.stderr)
        self.assertNotIn("Permission denied", result.stderr)

    def test_a_partial_folder_is_deleted_only_after_yes_and_a_new_one_is_prepared(self):
        package = Package(self.root)
        stale = package.partial("old")
        result = package.run(f"{self.root}\n1\noui\n\n")  # “oui” is still accepted
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Partial extraction folder found", result.stdout)
        self.assertIn("Partial folder deleted", result.stdout)
        self.assertFalse(stale.exists())
        folders = package.folders()
        self.assertEqual(len(folders), 1)
        self.assertTrue(complete(folders[0]))

    def test_without_yes_or_with_choice_2_the_partial_folder_stays_and_a_new_one_is_used(self):
        package = Package(self.root)
        stale = package.partial("old")
        for answers, said in ((f"{self.root}\n1\nno\n\n", "Nothing was deleted"),
                              (f"{self.root}\n2\n\n", "Partial folder left as it is"),
                              (f"{self.root}\n\n\n", "Partial folder left as it is")):
            with self.subTest(answers=answers):
                result = package.run(answers)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(said, result.stdout)
                self.assertTrue((stale / ".mint-restore-in-progress").is_file())
                self.assertTrue((stale / "home" / "alice" / "rodir" / "in.txt").is_file())
                self.assertNotIn("Resume", result.stdout)
        new = [folder for folder in package.folders() if folder != stale]
        self.assertEqual(len(new), 3)
        self.assertTrue(all(complete(folder) for folder in new))

    def test_an_unmarked_incomplete_folder_is_offered_but_a_complete_one_never(self):
        package = Package(self.root)
        orphan = package.partial("orphan", marker=None)  # left by 0.7.0's failed clean-up
        done = self.root / (PREFIX + "finished")
        (done / "RESTORE-ASSISTANT-INFO").mkdir(parents=True)
        (done / "RESTORE-ASSISTANT-INFO" / "CHATGPT-RESTORE-PROMPT.md").write_text("prompt")
        result = package.run(f"{self.root}\n1\nyes\n\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("Partial extraction folder found"), 1)
        self.assertFalse(orphan.exists())
        self.assertTrue((done / "RESTORE-ASSISTANT-INFO" / "CHATGPT-RESTORE-PROMPT.md").is_file())

    def test_the_folder_of_a_launcher_still_running_is_left_alone(self):
        package = Package(self.root)
        other = start_decoy_launcher()
        try:
            busy = package.partial("in-progress", marker=f"pid={other.pid}\nboot={boot_id()}\nstart={start_time(other.pid)}\n")
            older = package.partial("older-launcher", marker=f"pid={other.pid}\n")  # marker of a 0.7.0 launcher
            result = package.run(f"{self.root}\n\n")
        finally:
            stop_decoy(other)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("Extraction in progress in another run"), 2, result.stdout)
        self.assertNotIn("Partial extraction folder found", result.stdout)
        self.assertTrue(busy.exists() and older.exists())

    def test_a_reused_process_number_does_not_hide_a_partial_folder(self):
        """The number is alive and named RESTORE-CHATGPT, but it is another process (after a reboot)."""
        package = Package(self.root)
        other = start_decoy_launcher()
        try:
            later = str(int(start_time(other.pid)) + 1)
            stale = package.partial("redemarrage", marker=f"pid={other.pid}\nboot={boot_id()}\nstart={later}\n")
            other_boot = package.partial("other-start",
                                         marker=f"pid={other.pid}\nboot=00000000-0000-0000-0000-000000000000\nstart={start_time(other.pid)}\n")
            result = package.run(f"{self.root}\n1\nyes\n1\nyes\n\n")
        finally:
            stop_decoy(other)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Extraction in progress in another run", result.stdout)
        self.assertEqual(result.stdout.count("Partial folder deleted"), 2, result.stdout)
        self.assertFalse(stale.exists() or other_boot.exists())

    def test_the_launcher_writes_its_number_boot_and_start_time_in_the_marker(self):
        package = Package(self.root, failing_copy="RESTORE-GUIDE.md")
        write_script(self.root / "fake-bin" / "rm", "#!/bin/sh\nexit 1\n")  # keeps the marker for reading
        result = package.run(f"{self.root}\n\n\n")
        self.assertNotEqual(result.returncode, 0)
        marker = (package.folders()[0] / ".mint-restore-in-progress").read_text()
        lock = "lock=1\n" if shutil.which("flock") else ""
        self.assertRegex(marker, r"^pid=[0-9]+\nboot=[0-9a-f-]{36}\nstart=[0-9]+\n" + lock + "$")
        self.assertIn(f"boot={boot_id()}", marker)
        self.assertIn("offers", result.stderr)

    @unittest.skipUnless(bwrap_pid_namespace_works(), "bwrap with a pid namespace is not available")
    def test_in_a_pid_namespace_the_orphan_of_a_killed_launcher_is_offered(self):
        """The killed launcher was pid 2, and so is the next one."""
        package = Package(self.root)
        for marker in ("pid=2\n", f"pid=2\nboot={boot_id()}\nstart=1\n"):
            with self.subTest(marker=marker):
                stale = package.partial("tue", marker=marker)
                result = package.run(f"{self.root}\n1\nyes\n\n",
                                     prefix=("bwrap", "--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc"))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("Extraction in progress in another run", result.stdout)
                self.assertIn("Partial folder deleted", result.stdout)
                self.assertFalse(stale.exists())

    @unittest.skipUnless(bwrap_pid_namespace_works() and shutil.which("flock"), "bwrap or flock is not available")
    def test_a_folder_whose_marker_is_locked_is_left_alone_even_from_another_pid_namespace(self):
        """The launcher holds a lock on its marker; a lock is seen from any pid
        namespace, where the number in the marker can be the new launcher's own."""
        package = Package(self.root)
        marker = f"pid=2\nboot={boot_id()}\nstart=1\nlock=1\n"
        busy, free = package.partial("locked", marker=marker), package.partial("free", marker=marker)
        lock = busy / ".mint-restore-in-progress"
        holder = subprocess.Popen(["flock", str(lock), "sleep", "30"], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            while subprocess.run(["flock", "-n", str(lock), "true"], check=False).returncode == 0:
                self.assertLess(time.monotonic(), deadline, "the lock was never taken")
                time.sleep(0.05)
            result = package.run(f"{self.root}\n1\nyes\n\n",
                                 prefix=("bwrap", "--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc"))
        finally:
            stop_decoy(holder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("Extraction in progress in another run"), 1, result.stdout)
        self.assertEqual(result.stdout.count("Partial folder deleted"), 1, result.stdout)
        self.assertTrue(busy.exists())
        self.assertFalse(free.exists())

    def test_the_running_launcher_test_leaves_nothing_holding_its_output(self):
        """The old decoy left an orphan sleep 30 holding the output pipe, so a piped run waited 30 s."""
        root = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": f"{root}{os.pathsep}{root / 'tests'}", "PYTHONDONTWRITEBYTECODE": "1"}
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_restore_launcher_recovery.LauncherRecoveryTests."
                               "test_the_folder_of_a_launcher_still_running_is_left_alone"],
                              cwd=root, env=env, capture_output=True, text=True, timeout=25, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertLess(time.monotonic() - started, 10)

    def test_the_launcher_downloads_nothing_and_opens_the_agent_script_in_a_terminal(self):
        package = Package(self.root, read_only_folder=False)
        result = package.run(f"{self.root}\n\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        folder = package.folders()[0]
        agent = folder / "RESTORE-ASSISTANT-INFO" / "START-DESKTOP-COMMANDER.sh"
        self.assertTrue(os.access(agent, os.X_OK))
        self.assertEqual(agent.read_text().rstrip("\n"), restore_package_tools.agent_script().rstrip("\n"))
        self.assertEqual(json.loads((agent.parent / "DESKTOP-COMMANDER-SOURCE.json").read_text())
                         ["desktop_commander_version"], "0.3.7")
        self.assertEqual((package.logs / "terminal.log").read_text().split()[-3:], ["bash", "-l", str(agent)])
        self.assertFalse((package.logs / "curl.log").exists())
        self.assertIn("bash " + str(agent), result.stdout)

    def test_no_download_is_ever_piped_into_a_shell(self):
        for text in (restore_package_tools.chatgpt_script("mint-migration.tar.zst", STAMP),
                     restore_package_tools.agent_script(),
                     restore_package_tools.restore_assistant.desktop_commander_setup_guide(),
                     restore_package_tools.restore_assistant.desktop_commander_setup_prompt()):
            for bad in ("| sh", "|sh", "| bash", "remote-linux.sh", "@latest", "sudo npm", "sudo tar"):
                self.assertNotIn(bad, text.replace("never curl | sh", ""))


NODE = "24.11.1"
TARBALL = f"node-v{NODE}-linux-x64.tar.xz"
FAKE_NPM = r"""#!/bin/sh
printf '%s\n' "$*" >> "$LOGS/npm.log"
case "$1" in
  view)
    case "${FAKE_NPM_LATEST:-0.3.9}" in
      hang) exec sleep 60;;
      down) echo "npm error code ENOTFOUND" >&2; exit 1;;
      *) echo "${FAKE_NPM_LATEST:-0.3.9}"; exit 0;;
    esac;;
  install)
    prefix=""; spec=""
    while [ $# -gt 0 ]; do case "$1" in --prefix) prefix="$2"; shift 2;; @*) spec="$1"; shift;; *) shift;; esac; done
    version="${spec##*@}"
    mkdir -p "$prefix/node_modules/@wonderwhy-er/desktop-commander" "$prefix/node_modules/.bin"
    printf '{"name": "@wonderwhy-er/desktop-commander", "version": "%s"}\n' "$version" \
      > "$prefix/node_modules/@wonderwhy-er/desktop-commander/package.json"
    printf '#!/bin/sh\necho "AGENT $*" >> "$LOGS/agent.log"\nexit 3\n' > "$prefix/node_modules/.bin/desktop-commander"
    chmod +x "$prefix/node_modules/.bin/desktop-commander"
    exit 0;;
esac
exit 1
"""


class AgentScriptTests(unittest.TestCase):
    """START-DESKTOP-COMMANDER.sh with fake curl, node and npm; HOME is synthetic."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mint-mm-agent-")
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.info = root / "extracted" / "RESTORE-ASSISTANT-INFO"
        self.info.mkdir(parents=True)
        self.script = write_script(self.info / "START-DESKTOP-COMMANDER.sh", restore_package_tools.agent_script())
        self.logs = root / "logs"
        self.logs.mkdir()
        self.net = root / "nodejs.org"
        self.net.mkdir()
        fake = root / "fake-bin"
        fake.mkdir()
        # The Node.js of Linux Mint 22's own repositories, too old for Desktop Commander.
        write_script(fake / "node", "#!/bin/sh\necho v18.19.1\n")
        write_script(fake / "uname", "#!/bin/sh\necho x86_64\n")
        write_script(fake / "curl", r"""#!/bin/sh
printf '%s\n' "$*" >> "$LOGS/curl-args.log"
out=""; url=""
while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2;; -*) shift;; *) url="$1"; shift;; esac; done
printf '%s\n' "$url" >> "$LOGS/curl.log"
[ -n "${FAKE_NET-}" ] || { echo "curl: (6) Could not resolve host: nodejs.org" >&2; exit 6; }
[ -f "$FAKE_NET/${url##*/}" ] || { echo "curl: (22) The requested URL returned error: 404" >&2; exit 22; }
cat "$FAKE_NET/${url##*/}" > "$out"
""")
        # The real timeout, cut to 1 s so that a registry that never answers is quick to test.
        write_script(fake / "timeout", "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$LOGS/timeout.log\"\n"
                                       "[ \"$1\" = --foreground ] && shift\nshift\nexec /usr/bin/timeout --foreground 1 \"$@\"\n")
        self.env = {"HOME": str(self.home), "LOGS": str(self.logs), "LANG": "C.UTF-8",
                    "PATH": str(fake) + os.pathsep + "/usr/bin:/bin"}
        # A Node.js archive as nodejs.org lays it out, with a fake node and npm inside.
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:xz") as archive:
            for name, text in (("node", f"#!/bin/sh\necho v{NODE}\n"), ("npm", FAKE_NPM)):
                data = text.encode()
                member = tarfile.TarInfo(f"node-v{NODE}-linux-x64/bin/{name}")
                member.size, member.mode = len(data), 0o755
                archive.addfile(member, io.BytesIO(data))
        (self.net / TARBALL).write_bytes(buffer.getvalue())
        self.sha = hashlib.sha256(buffer.getvalue()).hexdigest()
        (self.net / "SHASUMS256.txt").write_text(f"{'0' * 64}  node-v{NODE}-darwin-arm64.tar.gz\n{self.sha}  {TARBALL}\n")
        (self.net / "index.json").write_text(json.dumps([
            {"version": "v25.0.0", "lts": False, "files": ["linux-x64"]},
            {"version": f"v{NODE}", "lts": "Krypton", "files": ["linux-x64", "osx-arm64-tar"]}]))

    def tearDown(self):
        make_writable(Path(self.temp.name))
        self.temp.cleanup()

    def record(self, dc="0.3.7", node=NODE):
        (self.info / "DESKTOP-COMMANDER-SOURCE.json").write_text(json.dumps(
            {"desktop_commander_version": dc, "node_version": node, "node_minimum": "22.12.0"}))

    def run_agent(self, answers, network=True, latest=None):
        env = {**self.env, **({"FAKE_NET": str(self.net)} if network else {}),
               **({"FAKE_NPM_LATEST": latest} if latest else {})}
        return subprocess.run(["bash", str(self.script)], input=answers, text=True, capture_output=True,
                              check=False, env=env, timeout=60)

    def log(self, name):
        path = self.logs / name
        return path.read_text() if path.exists() else ""

    def installed(self):
        return sorted(str(path.relative_to(self.home)) for path in self.home.rglob("*"))

    def test_network_blocked_keeps_the_window_open_with_an_explanation_and_installs_nothing(self):
        process = subprocess.Popen(["bash", str(self.script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, env=self.env)
        try:
            shown = b""
            deadline = time.monotonic() + 30
            while "Press Enter to close.".encode() not in shown and time.monotonic() < deadline:
                if select.select([process.stdout], [], [], 0.5)[0]:
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    shown += chunk
            still_open = process.poll() is None  # the prompt is out: the script now waits for Enter
            rest, _ = process.communicate(b"\n", timeout=30)
            output = (shown + rest).decode()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertTrue(still_open, output)
        self.assertEqual(process.returncode, 1, output)
        self.assertIn("Node.js 18.19.1 found", output)
        self.assertIn("FAILED: nodejs.org does not answer: the Internet connection may be down.", output)
        self.assertIn("Nothing was installed.", output)
        self.assertIn("Press Enter to close.", output)
        self.assertEqual(self.installed(), [])

    def test_a_wrong_checksum_is_refused_and_the_download_removed(self):
        (self.net / "SHASUMS256.txt").write_text(f"{'1' * 64}  {TARBALL}\n")
        result = self.run_agent("yes\nyes\n\n")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(f"FAILED: the SHA-256 sum of {TARBALL} does not match SHASUMS256.txt", result.stdout)
        self.assertNotIn("Type “yes”", result.stdout)
        self.assertFalse((self.info / "downloads" / TARBALL).exists())
        self.assertEqual(self.installed(), [])

    def test_node_is_shown_with_its_checksum_and_installed_only_after_yes(self):
        self.record()
        result = self.run_agent("non\n\n")
        self.assertEqual(result.returncode, 1, result.stdout)
        for shown in (f"https://nodejs.org/dist/v{NODE}/{TARBALL}", str(self.info / "downloads" / TARBALL),
                      f"SHA-256: {self.sha} (identical to SHASUMS256.txt of nodejs.org)",
                      "the version of the old computer", "without sudo"):
            self.assertIn(shown, result.stdout)
        self.assertIn("FAILED: installation of Node.js cancelled at your request.", result.stdout)
        self.assertEqual(self.installed(), [])
        self.assertNotIn("index.json", self.log("curl.log"))
        self.assertEqual(self.log("npm.log"), "")

    def test_the_latest_desktop_commander_is_shown_next_to_the_old_computers_and_installed_after_yes(self):
        """The old computer ran npx with “latest”; the resolved number is installed exactly."""
        self.record()
        view = "view @wonderwhy-er/desktop-commander version --fetch-retries=0 --fetch-timeout=15000"
        refused = self.run_agent("yes\nno\n\n")
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("Desktop Commander — old computer: 0.3.7; to be installed: 0.3.9 (latest)", refused.stdout)
        self.assertIn("Command: npm install --prefix", refused.stdout)
        self.assertIn("@wonderwhy-er/desktop-commander@0.3.9", refused.stdout)
        self.assertIn("FAILED: installation of Desktop Commander cancelled at your request.", refused.stdout)
        self.assertEqual(self.log("npm.log").splitlines(), [view])
        self.assertEqual(self.log("agent.log"), "")
        result = self.run_agent("yes\n\n")  # Node.js is there now: only Desktop Commander is asked
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn(f"Node.js {NODE} used", result.stdout)
        agent_dir = self.home / ".local/lib/mint-migration-agent/desktop-commander"
        self.assertEqual(self.log("npm.log").splitlines()[-1].split(), [
            "install", "--prefix", str(agent_dir), "--no-fund", "--no-audit", "@wonderwhy-er/desktop-commander@0.3.9"])
        self.assertIn("Desktop Commander 0.3.9 installed (old computer: 0.3.7).", result.stdout)
        self.assertEqual(self.log("agent.log").strip(), "AGENT remote")
        self.assertIn("FAILED: the Desktop Commander agent stopped with the code 3.", result.stdout)
        self.assertIn("To start it again: bash", result.stdout)
        self.assertIn("Press Enter to close.", result.stdout)
        again = self.run_agent("\n")  # already installed at latest: nothing is asked or downloaded
        self.assertEqual(again.returncode, 3)
        self.assertIn("Desktop Commander 0.3.9 is already installed", again.stdout)
        self.assertNotIn("Type “yes”", again.stdout)
        newer = self.run_agent("non\n\n", latest="0.4.0")  # a newer release: asked, and refusing keeps 0.3.9
        self.assertEqual(newer.returncode, 3, newer.stdout)
        self.assertIn("Version installed here at the moment: 0.3.9.", newer.stdout)
        self.assertIn("Update refused: Desktop Commander 0.3.9, already installed, is kept.", newer.stdout)
        self.assertNotIn("@0.4.0", self.log("npm.log"))

    def test_a_registry_that_does_not_answer_is_given_up_quickly_and_the_old_version_offered(self):
        """Npm view without retries, a 15 s fetch limit and a 30 s overall limit (1 s here)."""
        self.record()
        started = time.monotonic()
        result = self.run_agent("oui\nyes\n\n", latest="hang")
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertEqual(self.log("timeout.log").split()[:4], ["--foreground", "30", "npm", "view"])
        self.assertIn("--fetch-retries=0 --fetch-timeout=15000", self.log("npm.log"))
        self.assertIn("The npm registry does not answer: the latest version is unknown; "
                      "the version of the old computer is offered.", result.stdout)
        self.assertIn("to be installed: 0.3.7 (version of the old computer)", result.stdout)
        self.assertIn("@wonderwhy-er/desktop-commander@0.3.7", self.log("npm.log").splitlines()[-1])

    def test_downloads_refuse_a_redirect_away_from_https(self):
        """--proto-redir makes the rule for redirects explicit."""
        self.record()
        self.run_agent("non\n\n")
        calls = self.log("curl-args.log").splitlines()
        self.assertEqual(len(calls), 2, calls)
        for call in calls:
            self.assertIn("--proto =https --proto-redir =https --tlsv1.2", call)

    def test_an_installed_node_that_does_not_start_is_explained_not_downloaded_again(self):
        """Seen for real in a fresh Ubuntu 24.04: Node.js 26 needs libatomic1."""
        broken = self.home / ".local/lib/mint-migration-agent/node/current/bin"
        broken.mkdir(parents=True)
        write_script(broken / "node", "#!/bin/sh\necho \"node: error while loading shared libraries: libatomic.so.1: "
                                      "cannot open shared object file\" >&2\nexit 127\n")
        self.record()
        result = self.run_agent("yes\nyes\n\n")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sudo apt install libatomic1", result.stdout)
        self.assertIn("does not start", result.stdout)
        self.assertIn("Node.js will not be downloaded again", result.stdout)
        self.assertEqual(self.log("curl.log"), "")

    def test_an_unknown_version_is_asked_from_npm_and_shown_first(self):
        self.record(dc="inconnue", node="inconnue")  # value recorded by the versions before 1.0
        result = self.run_agent("yes\nyes\n\n", latest="0.3.8")
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn("https://nodejs.org/dist/index.json", self.log("curl.log"))
        self.assertIn("the current LTS version of nodejs.org", result.stdout)
        self.assertIn("Desktop Commander — old computer: unknown; to be installed: 0.3.8 (latest)", result.stdout)
        self.assertTrue(self.log("npm.log").splitlines()[0].startswith("view @wonderwhy-er/desktop-commander version"))
        self.assertIn("@wonderwhy-er/desktop-commander@0.3.8", self.log("npm.log").splitlines()[1])

    def test_with_no_registry_and_no_recorded_version_nothing_is_installed(self):
        self.record(dc="inconnue")
        result = self.run_agent("yes\n\n", latest="down")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAILED: the npm registry does not answer: the Internet connection may be down.", result.stdout)
        self.assertNotIn("install", self.log("npm.log"))
        self.assertIn("Press Enter to close.", result.stdout)


class SourceVersionTests(unittest.TestCase):
    def test_versions_are_read_from_the_npx_cache_and_node(self):
        with tempfile.TemporaryDirectory(prefix="mint-mm-dc-") as temp:
            home = Path(temp)
            for folder, version in (("aaa", "0.2.9"), ("bbb", "0.3.7")):
                place = home / ".npm/_npx" / folder / "node_modules/@wonderwhy-er/desktop-commander"
                place.mkdir(parents=True)
                (place / "package.json").write_text(json.dumps(
                    {"name": "@wonderwhy-er/desktop-commander", "version": version, "engines": {"node": ">=22.12.0"}}))

            def run(command, **_):
                answer = {"node": "v24.11.1\n"}.get(command[0])
                return subprocess.CompletedProcess(command, 0 if answer else 1, answer or "", "")

            found = restore_package_tools.desktop_commander_source(home, run=run, global_roots=[])
        self.assertEqual(found, {"desktop_commander_version": "0.3.7", "desktop_commander_found_in": "npx cache",
                                 "node_version": "24.11.1", "node_minimum": "22.12.0"})

    def test_nothing_readable_is_recorded_as_unknown(self):
        def run(command, **_):
            raise FileNotFoundError(command[0])

        with tempfile.TemporaryDirectory(prefix="mint-mm-dc-") as temp:
            found = restore_package_tools.desktop_commander_source(Path(temp), run=run, global_roots=[])
        self.assertEqual(found["desktop_commander_version"], "unknown")
        self.assertEqual(found["node_version"], "unknown")
        self.assertEqual(found["node_minimum"], "22.12.0")


if __name__ == "__main__":
    unittest.main()
