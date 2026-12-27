# Contributing

Thank you for your interest in Mint Migration Manager. This is a small project maintained in spare time: answers may take a while.

## Reporting a bug

Open an issue with the bug report form. The “Activity log” tab is usually the most useful part. It can contain the name of your account and of your files in paths: read it before you publish it. **Never attach a migration package, `NOT-INCLUDED.md` or `profile.json`**: they describe your whole computer, and the package holds your passwords.

## Setting up

```bash
git clone https://github.com/Helioth/mint-migration-manager.git
cd mint-migration-manager
sudo apt install xvfb xauth dbus-x11                    # for the tests that open the window
python3 -m unittest discover -s tests                   # one to two minutes
xvfb-run -a python3 tests/window_probe.py               # the real window, with a real analysis of an invented home folder
```

Seven tests need BleachBit 6 or Bubblewrap (`bwrap`); they are skipped without them. To check in a clean system, as the project does after every change, use the command of [`.github/workflows/tests.yml`](.github/workflows/tests.yml) with Docker.

The tests write only in temporary folders, use no network and never ask for administrator rights. Docker, libvirt, Flatpak and `pkexec` are replaced by simulated ones. **Never test a cleanup, a creation or a restoration on a real home folder from a test.**

## Code

| File | Role |
| --- | --- |
| `mint_migration_manager.py` | GTK 3 window |
| `engine.py` | analysis, inventory, creation of the package |
| `exclusion_policy.py` | the only rule that decides what is left out |
| `inventory_store.py` | saved analysis (SQLite) |
| `apt_profile.py`, `software_discovery.py` | added APT packages; publisher of the other programs |
| `system_collector.py`, `system_profile.py` | configuration of the system and of the desktop |
| `open_applications.py`, `single_instance.py` | open browsers and mail programs; one window for each account |
| `privileged_archive.py` | the copy, started by `pkexec` |
| `restore_*.py` | catalogue, guide, prompt, scripts and checks shipped in the package |
| `migration_manager_cleanup_engine.py`, `cleanup_targets.py`, `kernel_leftovers.py`, `bleachbit_preset.py` | cleanup; the last one protects Google Chrome |
| `privileged_cleanup.py` | the administrator part of the cleanup, started by `pkexec` |
| `app_update.py`, `version.py` | update of the program; its version number |

- Standard library only, except PyGObject for the window. Python 3.10 is the oldest version supported.
- Interface, messages, comments and documentation are in English. Messages are written for someone who does not know the vocabulary of Linux.
- A file left out must be announced: a new exclusion goes in `exclusion_policy.py`, with its reason and a proof other than a name.
- A tool that does not answer is a failure to report, not an empty list.
- A cleanup never follows a link, never leaves its folder, and leaves in place what is in use.
- The identifiers of the options and the names of the files in the package are read by the packages already made: do not change them.

## Pull requests

One subject per pull request, with the tests passing. Test data is invented: no personal path, no real account name. By contributing you agree that your work is published under the [MIT licence](LICENSE).

## Versions and releases

`APP_VERSION` in `version.py` follows [semantic versioning](https://semver.org). A release is made of this number, its entry in `CHANGELOG.md`, a commit on `main`, and a tag `vX.Y.Z`. The update button follows `main`, so `main` must always work. When the content of the saved analysis changes, increase `SCHEMA_VERSION` in `inventory_store.py`: the analysis is then made again.
