# Mint Migration Manager

**Move from one Linux Mint computer to another without cloning the system, and know exactly what was left behind.**

A disk image brings the drivers, the leftovers and the problems of the old computer to the new one. Mint Migration Manager does the opposite: the software is installed again from its source, the system and the desktop are adapted to the new machine, and your home folder is copied in full, except what a program provably makes again by itself. A second tab cleans the current computer.

![Main window with example data](docs/screenshot.png)

*Example data.*

> **The package is not encrypted, by choice**, so that it opens without a key on a new computer. It contains, in plain form, Wi-Fi and network share passwords, SSH and GPG keys, browser profiles and access tokens. Keep it on a medium that only you can read.

> **What has not been proven:** the creation and the extraction are covered by tests, and were tried with real packages on ext4, exFAT and NTFS disks. A complete move to a second, new computer has not been documented yet. Keep the old computer and a copy of the package until everything has been checked.

## What a package contains

### The home folder

Everything is taken by default: hidden folders, folders of no known category, Wine prefixes. An item is only left out in two cases:

- it is **made again by a program, and this can be proven**: trash, `~/.cache`, browser caches, `node_modules` next to its `package.json`, Python virtual environment (the list of its packages is kept), build folder next to its project file, folder marked with `CACHEDIR.TAG`. A name alone (“target”, “build”, “Cache”) is never enough inside your documents;
- it **cannot be read** by your account, or is on a network share or another disk.

In both cases it appears in **“Not included”**, with its path, its size and the reason: a button before the creation, then `NOT-INCLUDED.md` in the package. A single rule (`exclusion_policy.py`) serves the inventory and the archive: what is announced is what is copied. Ollama models and Timeshift snapshots are left on purpose and named apart.

### The system

Copied as a reference, never to be put back as a whole, with an index that says for each file where it comes from and why it is there: APT repositories, keys and preferences; Wi-Fi and VPN connections (NetworkManager, netplan, WireGuard, OpenVPN); `/etc/fstab` and the credentials of the network shares; services, timers, cron jobs, udev and sysctl rules, firewall; scripts added to `/usr/local`; every file of `/etc` that was added, or changed from its package.

Never copied: `/etc/shadow`, `/etc/gshadow`, SSH host keys, `machine-id`.

### The desktop

All the Dconf settings as text, extracts for Cinnamon, Nemo and GNOME, and the local themes, icons, fonts, applets, extensions, desklets, Nemo actions and wallpapers.

### The software

| Source | How it migrates |
| --- | --- |
| APT | list of the software **you** added, with its repository, separate from the base of the distribution and from the kernels; packages installed from a `.deb` file and held versions listed apart |
| Flatpak, Snap | identifier, version, branch and address of the repository |
| pipx, npm, Cargo, VS Code extensions | installed again from their registries |
| Ollama | name, size and digest of each model, read on the disk even when the server is stopped; Modelfile of the models you created |
| AppImage, Wine, programs without a package | publisher identified when there is proof; otherwise listed for review |

A repository found on GitHub by its name alone stays a candidate to be confirmed. No remote script and no installer is started automatically.

### Docker, virtual machines, Waydroid

- **Docker**: images, volumes and mounts. The running containers are stopped during the copy, then started again, even after a failure or a cancellation.
- **Virtual machines** (libvirt): disks, UEFI NVRAM, software TPM and base files. A machine that is running stops the creation. A disk that is not a file is named, to be copied apart.
- **Waydroid**: Android environment and user data.

## Installation

You need Linux Mint, Ubuntu, Debian or a distribution built on them, Python 3.10 or later, and:

```bash
sudo apt install git python3-gi gir1.2-gtk-3.0 zstd xz-utils acl pkexec
git clone https://github.com/Helioth/mint-migration-manager.git ~/Applications/Mint-Migration-Manager
~/Applications/Mint-Migration-Manager/install.sh      # adds the menu entry of the current user
```

There is nothing to compile and no Python package to download.

Optional, for the first two lines of the Cleanup tab: **BleachBit 6**, from [its download page](https://www.bleachbit.org/download/linux). The repositories of Linux Mint only have an older version (4.6.0 in Linux Mint 22, 5.0.2 in Linux Mint 27), which this program refuses because it can erase more in Google Chrome. Take the `.deb` package made for your system; if Linux Mint 27 is not in the list, take the one for Ubuntu 26.04. The AppImage is not suitable: the administrator line only starts `/usr/bin/bleachbit`.

## Creating a package

1. Read the “Not included…” list. The numbers and sizes follow the boxes immediately.
2. Choose the destination (ext4, exFAT or NTFS; FAT32 cannot hold a file of more than 4 GB) and the compression.
3. Close the browsers and the mail program. If one of them is still using a profile that is about to be copied, it is named before the copy starts.
4. “Create the unencrypted package”. The administrator authorisation is asked for once.

Two different things are announced at the end:

- **the archive is sound**: it was written to the disk itself, read again in full, and compared with its manifest;
- **the chosen data is in it**: if the disk of a virtual machine, a Docker volume or a whole folder is missing, or if the source disk could not read a file, the title is “Package created, but incomplete”, never a success. The items are named.

When a tool did not answer during the analysis (Flatpak, npm, Docker, virsh…), the program says so: an empty list does not mean that nothing was installed.

## Restoring

On the new computer, start `RESTORE.sh`, at the root of the package. It checks the SHA-256 sums and the paths of the archive, and extracts it into a working folder without touching anything else.

The rest is done **with an AI assistant**: ChatGPT connected to the computer by [Remote Desktop Commander](https://chatgpt.com/apps/remote-desktop-commander/asdk_app_6a057d268ebc81919918d37eec718425). The package contains the prompt, which names the files and the order to follow: network, APT repositories, software, system configuration, data, desktop, then Docker, virtual machines and Waydroid. Each batch of writes is shown, approved, backed up, then checked. The assistant speaks your language.

Know what this implies before you choose it:

- you need a ChatGPT account, and what the assistant displays goes through the servers of OpenAI and of Desktop Commander. The prompt forbids it to display secrets, which is an instruction, not a barrier;
- the folders allowed in Desktop Commander limit its file tools, not its commands: it is not a sandbox;
- there is no automatic merge and no script that overwrites the home folder. Without the assistant, `RESTORE-GUIDE.md`, `RESTORE-CATALOG.md` and `SOFTWARE-CATALOG.md` can be followed by hand.

Node.js, if it is missing, comes from nodejs.org with its published SHA-256 sum, and Desktop Commander from npm at a displayed version. Each installation waits for a “yes” and stays in the home folder. An extraction that was interrupted never passes for a complete one.

```text
Mint-Migration-*/
├── RESTORE.sh
├── mint-migration-*.tar.zst  (or .tar.xz)
└── RESTORE-INFO/
    ├── RESTORE-GUIDE.md, CHATGPT-RESTORE-PROMPT.md, DESKTOP-COMMANDER-SETUP.md
    ├── NOT-INCLUDED.md, COPY_WARNINGS.json
    ├── RESTORE-CATALOG.md and .json, SOFTWARE-CATALOG.md
    └── manifest-summary.json, SHA256SUMS.txt
```

The passwords and cookies of Chrome are encrypted with the “Login” keyring of `~/.local/share/keyrings/`, which is in the package. Put it back in place **before** opening Chrome, with the same session password. The guide explains it.

## Cleaning

“Analyse” deletes nothing and asks for no password: it shows what each line would free. “Clean the selection” only acts on the ticked lines.

| Line | Rule |
| --- | --- |
| BleachBit (user, administrator) | the boxes saved in BleachBit 6, which this program never changes |
| Flatpak | components that have become useless; no application data |
| Old kernels | headers, tools and modules whose kernel is no longer installed, never the kernel in use |
| Chrome, Chromium | offline copies of web sites |
| VS Code | extensions marked as obsolete, cached code, logs |
| Caches | Mesa, Qt, npm, npx, PaddleX |
| Data of uninstalled Flatpaks | not ticked: it may contain documents |

**Google Chrome is protected.** The BleachBit line is not started if the saved boxes, a personal cleaner or the preview of BleachBit itself would erase the passwords, cookies or sessions of Chrome, or if this cannot be checked. The program then names the box to untick. As a second barrier, BleachBit itself is told to leave out the cookies, passwords, session, site data and sync boxes of Chrome, even if one is ticked after the check. The other browsers follow your choices.

Links are never followed, and what is in use stays in place. The size announced at the end is the one really freed.

## Compatibility

State of version 1.0.2, in December 2026:

| System | State | What was checked |
| --- | --- | --- |
| Linux Mint 22.3, Cinnamon, X11 | **Used on a real computer** | analysis and cleanup; creation and extraction of small packages |
| Linux Mint 22 and 27, Ubuntu 22.04, 24.04 and 26.04, Debian 13 | **Tested in containers** | the packages above and the regression tests, among them a real archive created, checked and extracted, and a real analysis in the real window, on a virtual screen, after every change ([results](https://github.com/Helioth/mint-migration-manager/actions/workflows/tests.yml)); Docker, libvirt, Flatpak and the administrator rights are simulated |
| Linux Mint 21, LMDE 7 | Should work, not tried | built on Ubuntu 22.04 and Debian 13 |
| Other desktops than Cinnamon | Partly supported | all Dconf settings are taken; the guide is only detailed for Cinnamon, Nemo and GNOME |
| Fedora, openSUSE, Arch Linux and others without APT | Not supported | the program says so when it starts; the home folder can still be copied |

## Your data

The analysis stays in `~/.local/state/mint-migration-manager/` (readable by you only): paths, sizes and dates, never contents. There is no account and no telemetry. The program updates itself from GitHub when you ask for it. During an analysis it also queries GitHub, the npm registry and openmpt.org, to find the publisher and the latest version of software installed without a package: only the name of this software is sent.

## Limits

- No test replaces a real move to a second computer.
- A database copied while its program is writing to it may be damaged: that is why the open browsers are named first, and the changed files listed afterwards.
- The publisher of a program installed by hand cannot always be found: it is then listed for you to decide.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Vulnerabilities: [SECURITY.md](SECURITY.md). Changes: [CHANGELOG.md](CHANGELOG.md).

## Licence

[MIT](LICENSE). This project is not affiliated with Linux Mint, OpenAI, Desktop Commander, BleachBit or the publishers of the software it recognises.
