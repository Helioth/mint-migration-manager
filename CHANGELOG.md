# Changelog

## Version 1.0.2 — 2026-12-29

- When BleachBit is missing or too old, the program says exactly what to install: the `.deb` package of BleachBit 6 from [its download page](https://www.bleachbit.org/download/linux), not the AppImage, and the package for Ubuntu 26.04 on Linux Mint 27 if that system is not listed. Until now, a computer without BleachBit was sent to the `bleachbit` package of the distribution (4.6.0 in Linux Mint 22, 5.0.2 in Linux Mint 27), which the Cleanup tab then refused. The README, the restore guide and the restore prompt say the same. Thanks to Andrew Ziem for the versions ([#1](https://github.com/Helioth/mint-migration-manager/pull/1)).
- The profiles of Google Chrome Canary are protected from the cleanup like those of the other versions of Chrome. BleachBit cleans them from version 6.0.7.
- Tested on Linux Mint 27 after every change.

## Version 1.0.1 — 2026-12-28

- Google Chrome has a second protection in the Cleanup tab: BleachBit itself is told to leave out the cookies, passwords, session, site data and sync boxes of Chrome (`--except`), in its preview and in its cleaning, for the user and for the administrator. A box ticked between the check and the cleaning can no longer erase them. The line is still refused, and the box named, when one of them is ticked. Contributed by Andrew Ziem ([#1](https://github.com/Helioth/mint-migration-manager/pull/1)).

## Version 1.0.0 — 2026-12-27

- First public version. The interface, the restore guides, the scripts placed in the package and the source code are in English. The restore prompt asks the assistant to talk to you in your own language.
- The restore scripts accept “yes” and “oui”. Packages created by the earlier versions are still restored and converted.
- Update Scout, formerly Mint Update Scout, is recognised under both names.
- On a system without APT, the program says at the start that it only supports Debian, Ubuntu, Linux Mint and the distributions built on them, instead of showing an empty inventory.
- Python 3.10 is supported (Ubuntu 22.04 and the distributions built on it), and the title bar is readable with light desktop themes.
- `install.sh` adds the menu entry and names the missing packages.
- MIT licence, contribution guide, security policy, tests on every change.

## Before 1.0.0

- Versions 0.2 to 0.7 were private, in December 2026. The rules that still shape the program come from them.
- **0.2 to 0.4**: package without encryption, in one archive; destinations formatted as FAT32 refused; three compression profiles with an estimate of the size, the duration and the space needed.
- **0.5**: archive checked before the extraction (paths, links, structure); numbers and sizes that add up; NTFS destinations; virtual machines, Waydroid and Docker mounts handled apart; one `RESTORE.sh` at the root of the package, everything else in `RESTORE-INFO`.
- **0.6**: software is installed again from its source instead of being copied; portable profile of the desktop; a single restore path, with ChatGPT and Remote Desktop Commander; Cleanup tab that follows the choices saved in BleachBit, with one administrator authorisation.
- **0.7.0**: the whole home folder is taken, except what is proven to be made again by a program, and every item left out is named with its size and the reason. APT repositories, network connections, mounts and changed files of `/etc` are part of the package. Ollama models and Timeshift snapshots are left on purpose. The passwords, cookies and sessions of Google Chrome are always protected from the cleanup. Creation can be cancelled, and an interrupted extraction never passes for a complete one.
- **0.7.2**: a package that lacks an essential item is never announced as a success; a tool that does not answer is not confused with “nothing installed”; the archive is written to the disk itself, then read again, before the success is announced.
- **0.7.3**: a single window for each account; a Docker container that does not start again after the copy is named with the command to run; containers started with `--rm` are never stopped.
