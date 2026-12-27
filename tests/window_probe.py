"""Real window in a virtual screen: starts it, lets it analyse the system, reads the table, closes it.

    xvfb-run -a python3 tests/window_probe.py [picture.png]

The home folder is temporary, its content is invented and there is no network. The rest of the
system is only read. With a file name, a picture of the window is saved, with an invented computer.
"""
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WAIT = 120
MIB = 1024 ** 2


def refuse_network(host, *_args, **_kwargs):
    raise OSError(f"network forbidden during the test ({host})")


def prepare(home, real_size=False):
    """Invented home folder. The large files are holes, except for a picture: they take no place on the disk."""
    files = {
        "Documents/Accounts 2026.ods": 1, "Documents/Letters/Lease.odt": 1, "Documents/Thesis.pdf": 38,
        "Pictures/Holiday/IMG_0001.jpg": 6, "Pictures/Holiday/IMG_0002.jpg": 7, "Pictures/Scans/Family.tif": 412,
        "Music/Concert.flac": 640, "Videos/Birthday.mkv": 1900, "Downloads/manual.pdf": 24,
        ".config/google-chrome/Default/Login Data": 1, ".mozilla/firefox/abc.default/places.sqlite": 20,
        ".thunderbird/xyz.default/Mail/Inbox": 890, ".ssh/config": 1, ".local/share/keyrings/login.keyring": 1,
        ".themes/Example-Dark/index.theme": 1, ".local/share/fonts/Example.ttf": 2,
        "Games/Example Quest/data.pak": 1300, "Projects/website/package.json": 1,
        "Projects/website/node_modules/left/index.js": 90, ".cache/thumbnails/one.png": 300,
    }
    for name, size in files.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".json":
            path.write_text("{}")
            continue
        with path.open("wb") as stream:
            if real_size:
                os.posix_fallocate(stream.fileno(), 0, size * MIB)
            else:
                stream.truncate(size * MIB)
    (home / ".config/user-dirs.dirs").write_text("".join(       # as in any desktop session
        f'XDG_{name}_DIR="$HOME/{folder}"\n' for name, folder in (
            ("DOWNLOAD", "Downloads"), ("DOCUMENTS", "Documents"), ("MUSIC", "Music"),
            ("PICTURES", "Pictures"), ("VIDEOS", "Videos"))))
    for number in range(400):
        (home / "Pictures" / f"DSC_{number:04}.jpg").write_bytes(b"example")
    return len(files) + 400


def main():
    with tempfile.TemporaryDirectory(prefix="mmm-window-") as folder:
        home = Path(folder) / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        for variable in [name for name in os.environ if name.startswith("XDG_") and name.endswith(("_HOME", "_DIR"))]:
            del os.environ[variable]
        count = prepare(home, real_size=len(sys.argv) > 1)
        socket.getaddrinfo = refuse_network
        sys.path.insert(0, str(ROOT))
        import mint_migration_manager as app
        from gi.repository import Gtk

        def pump(condition):
            end = time.monotonic() + WAIT
            while time.monotonic() < end:
                while Gtk.events_pending():
                    Gtk.main_iteration_do(False)
                if condition():
                    return True
                time.sleep(0.02)
            return False

        errors, closed = [], []
        app.MainWindow.message = lambda self, title, body, error=False: errors.append((title, body))
        window = app.MainWindow()
        window.disconnect_by_func(Gtk.main_quit)        # no main loop here, see pump()
        window.connect("destroy", lambda *_: closed.append(True))
        window.show_all()
        assert pump(lambda: window.report is not None or errors), "the analysis did not end"
        assert window.get_titlebar().get_style_context().get_property(
            "background-image", Gtk.StateFlags.NORMAL) is None, "the theme covers the colour of the title bar"
        assert not errors, errors
        paths = {str(entry[0]) for entry in window.inventory_cache["entries"]}
        for name in ("Documents/Thesis.pdf", ".ssh/config", "Games/Example Quest/data.pak"):
            assert str(home / name) in paths, name
        for name in (".cache/thumbnails/one.png", "Projects/website/node_modules/left/index.js"):
            assert str(home / name) not in paths, name
        assert window.plan["files"] >= count - 2, window.plan["files"]
        if app.engine.apt_available():
            assert window.report["summary"]["dpkg_packages"] > 100, window.report["summary"]
        assert (home / ".local/state/mint-migration-manager/inventory.sqlite3").is_file(), "nothing saved"
        if len(sys.argv) > 1:
            rows = window.system_info_rows
            window.system_info_model[rows["system"]][1] = "Linux Mint 22.3 · kernel 6.17.0-1-generic · x86_64 · example"
            window.system_info_model[rows["cpu_ram"]][1] = "Example processor · RAM: 16.0 GiB"
            window.system_info_model[rows["gpu"]][1] = "Example graphics"
            window.dest_entry.set_text("/media/example/Backup")
            end = time.monotonic() + 1.5
            pump(lambda: time.monotonic() > end)
            from gi.repository import Gdk
            surface = window.get_window()
            Gdk.pixbuf_get_from_window(surface, 0, 0, surface.get_width(), surface.get_height()).savev(
                sys.argv[1], "png", [], [])
        window.close()
        assert pump(lambda: closed), "the window did not close"
        print(f"Window: {window.plan['files']} files listed, analysis and closing correct")


if __name__ == "__main__":
    main()
