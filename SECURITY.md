# Security policy

## Supported version

Only the latest version is supported. Fixes are published on `main`.

## Reporting a vulnerability

Please do not open a public issue. Use [private vulnerability reporting](https://github.com/Helioth/mint-migration-manager/security/advisories/new) on GitHub, with the steps to reproduce the problem. Never send a real migration package.

This is a spare-time project: there is no guaranteed response time and no bounty.

## What the package exposes

The package is **not encrypted, by choice**. Whoever can read it can read your Wi-Fi and network share passwords, your SSH and GPG keys, your browser profiles and your access tokens. The archive is created readable by you only (mode 600), but exFAT and NTFS disks ignore these rights. Encrypt the medium (LUKS, for example) if it can be lost, and erase the package when the move is finished.

`/etc/shadow`, `/etc/gshadow`, the SSH host keys and `machine-id` are never copied.

## What runs as administrator

`pkexec` starts two helpers, and nothing else, after the password window of the system:

- `privileged_archive.py` reads the chosen folders and writes the archive at the chosen destination. It does not change the source files;
- `privileged_cleanup.py` runs the ticked lines that need these rights: BleachBit with the boxes saved for the administrator, the useless components of Flatpak, and the leftovers of old kernels.

Both are files of your own account. Another program running under your account could change them before you type your password: such a program could already do anything you can do.

## What a restoration trusts

`RESTORE.sh` checks the SHA-256 sums and the paths of the archive, then extracts it without administrator rights into a new folder. These sums detect damage, not a deliberate change: someone who can write to the medium can replace the archive and its sums. Only restore a package that has never left your hands.

Node.js comes from nodejs.org and is compared with the SHA-256 sum published by the same site. Desktop Commander comes from npm, at a version shown before the installation. The AI assistant works with the rights of your account, and what it displays goes through the servers of its publisher. The prompt forbids it to display secrets: this is an instruction, not a barrier.

## What an analysis may do

Read files, metadata and the configuration of the system, run the listing commands of tools it knows (`dpkg`, `flatpak`, `docker`, `virsh`, `npm`…), and query GitHub, the npm registry and openmpt.org over HTTPS. It changes nothing outside its own folder. An analysis that writes elsewhere, a cleanup that leaves its folder, or a cleanup that erases the saved passwords of Google Chrome is a serious problem to report.
