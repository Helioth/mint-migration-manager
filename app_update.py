#!/usr/bin/python3
"""Update of the program from GitHub, with an unambiguous result.

Three outcomes only, each with its own title: “Update installed”,
“Already up to date”, “Update impossible”. The decision relies on the exit
codes of git and on stable outputs (rev-list, status --porcelain), never on a
message of git, which depends on the language. The versions are read in the
files of the program, before and after.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
from datetime import datetime
from pathlib import Path

INSTALLED, UP_TO_DATE, IMPOSSIBLE = "installed", "up_to_date", "impossible"
TITLES = {
    INSTALLED: "Update installed",
    UP_TO_DATE: "Already up to date",
    IMPOSSIBLE: "Update impossible",
}
CHANGELOG = "CHANGELOG.md"
NOTHING_CHANGED = "Nothing was changed."
FETCH_SECONDS = 90
LOCAL_SECONDS = 20
MAX_FILES_SHOWN = 8
MAX_NOTES = 3
_VERSION = re.compile(r'^APP_VERSION\s*=\s*["\']([^"\']+)["\']', re.M)
# Never ask for a password in a terminal that nobody sees, and keep git quiet.
GIT_ENVIRONMENT = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "SSH_ASKPASS": "/bin/false",
                   "GIT_SSH_COMMAND": "ssh -o BatchMode=yes", "GIT_MERGE_AUTOEDIT": "no"}


class _Stop(Exception):
    """The update cannot go on; the message is the plain reason and what to do."""


def file_version(root):
    """APP_VERSION as written in version.py, or None when it cannot be read."""
    try:
        match = _VERSION.search(Path(root, "version.py").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    return match.group(1) if match else None


def release_notes(root, version, limit=MAX_NOTES):
    """First lines of the history section of this version."""
    try:
        text = Path(root, CHANGELOG).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    notes, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            if inside:
                break
            inside = bool(version) and line.startswith(f"## Version {version} ")
        elif inside and line.startswith("- "):
            notes.append(line[2:].strip())
    return notes[:limit]


def remote_host(url):
    """Host name of a git URL, or "" for a local path."""
    url = url.strip()
    match = re.match(r"^[a-z][a-z0-9+.-]*://(?:[^@/]*@)?(\[[^\]]+\]|[^/:]+)", url, re.I)
    if match:
        return "" if url.lower().startswith("file://") else match.group(1).strip("[]")
    match = re.match(r"^(?:[^@/]+@)?([^/:]+):(?!//)", url)  # scp form: git@github.com:account/repository
    return match.group(1) if match and not url.startswith(("/", ".")) else ""


def _plural(count, word):
    return f"{count} {word}" + ("s" if count != 1 else "")


def _changed_files(porcelain):
    """Names from `git status --porcelain -z`, with a plain word for each kind."""
    found, entries, index = [], porcelain.split("\0"), 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        code, name = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            index += 1  # the next field is the former name
        kind = ("added" if code == "??" else "deleted" if "D" in code else
                "renamed" if "R" in code else "modified")
        found.append(f"{name} ({kind})")
    return found


class Updater:
    """Check GitHub and install by fast-forward only. Never touches local work."""

    def __init__(self, root, running_version, run=subprocess.run, resolve=socket.getaddrinfo, now=datetime.now):
        self.root = str(Path(root).resolve())
        self.running_version = running_version
        self._run = run
        self._resolve = resolve
        self._now = now

    def git(self, *arguments, timeout=LOCAL_SECONDS):
        environment = {**os.environ, **GIT_ENVIRONMENT}
        try:
            done = self._run(["git", "-C", self.root, *arguments], capture_output=True, encoding="utf-8",
                             errors="replace", timeout=timeout, env=environment, stdin=subprocess.DEVNULL, check=False)
        except FileNotFoundError:
            raise _Stop("The program git is not installed on this computer. Install it with "
                        "“sudo apt install git”, then try again.") from None
        except subprocess.TimeoutExpired:
            raise _Stop("git did not answer in time (" + str(timeout) + " s). Try again later.") from None
        return done.returncode, done.stdout or ""

    def _must(self, reason, *arguments, timeout=LOCAL_SECONDS):
        code, out = self.git(*arguments, timeout=timeout)
        if code:
            raise _Stop(reason)
        return out.strip()

    def _quoted_root(self):
        return "'" + self.root.replace("'", "'\\''") + "'"

    def _where(self):
        """Check that this folder is a git copy of the program, on a branch, with an origin."""
        code, top = self.git("rev-parse", "--show-toplevel")
        if code or os.path.realpath(top.strip()) != self.root:
            raise _Stop(
                "This folder is not a git copy of the program (it was probably installed from an "
                "archive). To receive updates, install it again with “git clone”.")
        code, url = self.git("remote", "get-url", "origin")
        if code:
            raise _Stop(
                "No GitHub repository is linked to this copy (no “origin” repository). Add it with "
                f"“git -C {self._quoted_root()} remote add origin ADDRESS-OF-THE-REPOSITORY”, then try again.")
        code, branch = self.git("symbolic-ref", "--quiet", "--short", "HEAD")
        if code:
            raise _Stop(
                "This copy is on no branch: it is frozen on one exact version. Go back to the "
                f"main branch with “git -C {self._quoted_root()} switch main”, then try again.")
        return url.strip(), branch.strip()

    def _fetch(self, url):
        code, _ = self.git("fetch", "--quiet", "--prune", "origin", timeout=FETCH_SECONDS)
        if not code:
            return
        host = remote_host(url)
        if host:
            try:
                self._resolve(host, 443)
            except (OSError, UnicodeError):
                raise _Stop(f"No network connection: {host} cannot be reached. Check the connection to the "
                            "Internet, then try again.") from None
            raise _Stop(f"{host} refused the request: repository not found or access denied. For a private "
                        "repository, check that this account can sign in to it (git credentials or SSH key), then try again.")
        raise _Stop("The original repository of this copy cannot be reached: " + url + ".")

    def check(self):
        """Return {kind, title, body, before, after, ...}. Only a fast-forward ever changes files."""
        checked = self._now().strftime("%Y-%m-%d at %H:%M")
        before = file_version(self.root)
        try:
            url, branch = self._where()
            self._fetch(url)
            upstream = f"origin/{branch}"
            code, _ = self.git("rev-parse", "--verify", "--quiet", upstream + "^{commit}")
            if code:
                raise _Stop(f"The branch “{branch}” does not exist on GitHub.")
            counts = self._must("This copy cannot be compared with GitHub.",
                                "rev-list", "--left-right", "--count", f"HEAD...{upstream}").split()
            ahead, behind = (int(counts[0]), int(counts[1])) if len(counts) == 2 else (0, 0)
            code, porcelain = self.git("status", "--porcelain=v1", "-z", "--untracked-files=all")
            if code:
                raise _Stop("The state of the files of the program cannot be read.")
            changed = _changed_files(porcelain)
            waiting = (f"GitHub has {_plural(behind, 'change')} to install. " if behind else
                       "GitHub has no more recent version. ")
            if changed:
                shown = ", ".join(changed[:MAX_FILES_SHOWN]) + (
                    f" and {len(changed) - MAX_FILES_SHOWN} more" if len(changed) > MAX_FILES_SHOWN else "")
                raise _Stop(
                    "Files of the program were changed on this computer: " + shown + ". "
                    + waiting + "To put them aside without losing them, then try again: "
                    f"“git -C {self._quoted_root()} stash --include-untracked”.")
            if ahead and behind:
                raise _Stop(
                    f"This copy and GitHub have each changed on their own ({_plural(ahead, 'change')} here, "
                    f"{_plural(behind, 'change')} on GitHub). An automatic installation would overwrite "
                    "one or the other: they have to be joined by hand (git pull --rebase).")
            if ahead:
                raise _Stop(
                    f"This copy is ahead of GitHub: {_plural(ahead, 'change')} "
                    + ("recorded here is not published there" if ahead == 1 else "recorded here are not published there")
                    + ". There is nothing to install; publish them (git push) to find them elsewhere.")
            if not behind:
                body = f"Version {before or 'unknown'}, checked on {checked}: it is the latest one published on GitHub."
                if before and self.running_version and before != self.running_version:
                    body += (f" Version {self.running_version} is still running: restart the application "
                             f"to use {before}.")
                return self._outcome(UP_TO_DATE, body, before, before)
            head = self._must("The current version of this copy cannot be read.", "rev-parse", "HEAD")
        except _Stop as stop:
            return self._outcome(IMPOSSIBLE, f"{stop} {NOTHING_CHANGED}", before, before)
        # From here files may have changed: “nothing was changed” must be checked, never assumed.
        try:
            code, _ = self.git("merge", "--ff-only", "--quiet", upstream, timeout=FETCH_SECONDS)
        except _Stop:
            code = 1  # stopped in the middle, or just after its end
        if code:
            return self._failed_install(head, upstream, before, behind)
        return self._installed(before, file_version(self.root), behind, self._changed_since(head))

    def _changed_since(self, head):
        """Number of files the update changed; None when git does not say (the update stays installed)."""
        try:
            code, names = self.git("diff", "--name-only", "-z", head, "HEAD")
        except _Stop:
            return None
        return None if code else len([name for name in names.split("\0") if name])

    def _failed_install(self, head, upstream="", before=None, behind=0):
        try:
            code, now = self.git("rev-parse", "HEAD")
            failed, state = self.git("status", "--porcelain=v1", "-z", "--untracked-files=all")
            code, clean = code or failed, not state.strip("\0\n")
            target = self.git("rev-parse", upstream)[1].strip() if upstream else ""
        except _Stop:
            code, now, clean, target = 1, "", False, ""
        if not code and clean and target and now.strip() == target != head:
            return self._installed(before, file_version(self.root), behind, self._changed_since(head))
        lock = Path(self.root, ".git", "index.lock")
        held = (f" A git lock was left behind: if no other git is running, delete {lock}." if lock.exists()
                else "")
        if not code and now.strip() == head and clean:
            return self._outcome(
                IMPOSSIBLE, "The installation failed (write permission, or full disk?). " + NOTHING_CHANGED
                + held, file_version(self.root), file_version(self.root))
        return self._outcome(
            IMPOSSIBLE, "The installation stopped on the way: some of the files may have "
            "changed. To go back to the previous state: "
            f"“git -C {self._quoted_root()} reset --hard {head[:12]}”, then try again." + held,
            None, file_version(self.root))

    def _installed(self, before, after, commits, files):
        lines = [f"Version {before or 'unknown'} → {after or 'unknown'}: {_plural(commits, 'change')} "
                 "installed"
                 + (f" ({_plural(files, 'file')})." if files is not None else ".")]
        notes = release_notes(self.root, after) if after and after != before else []
        if notes:
            lines.append(f"What is new in {after}:")
            lines += ["• " + note for note in notes]
        elif after == before and after:
            lines.append("The version number does not change: fixes published without a new version.")
        elif not after:
            lines.append("The number of the new version could not be read in its files.")
        elif after:
            lines.append(f"The version history does not describe {after} yet.")
        running = self.running_version or before or "before the update"
        lines.append(f"Version {running} keeps running until the application is restarted.")
        return self._outcome(INSTALLED, "\n".join(lines), before, after)

    def _outcome(self, kind, body, before, after):
        return {"kind": kind, "title": TITLES[kind], "body": body, "before": before, "after": after}


def check_and_update(root, running_version, **options):
    return Updater(root, running_version, **options).check()
