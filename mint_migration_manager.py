#!/usr/bin/python3
"""GTK 3 graphical interface of Mint Migration Manager."""
import json
import os
import re
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path

import app_update
import single_instance
from inventory_store import InventoryStore
from version import APP_VERSION

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gio, Gtk, GLib, Gdk, Pango

ROOT = Path(__file__).resolve().parent
SCRIPT = Path(__file__).resolve()
STATE_DIR = Path.home() / ".local/state/mint-migration-manager"
PREFERENCES_FILE = STATE_DIR / "preferences.json"
INVENTORY_DATABASE = STATE_DIR / "inventory.sqlite3"
WINDOW_STATE = Path.home() / ".config/mint-migration-manager/window.json"
INSTANCE_LOCK = STATE_DIR / "instance.lock"
APPLICATION_ID = "io.github.helioth.MintMigrationManager"
APP_ICON = ROOT / "assets/mint-migration-manager.svg"
REPO_URL = "https://github.com/Helioth/mint-migration-manager"
SYSTEM_KEY_WIDTH = 135
SYSTEM_DETAIL_WIDTH = 280
METRIC_NAME_WIDTH = 300
# Columns of the cleanup table.
TICKED, LABEL, SIZE, STATE, IDENTITY, SELECTABLE, WEIGHT = range(7)
sys.path.insert(0, str(ROOT))
import engine
import migration_manager_cleanup_engine as cleanup
import open_applications

CSS = b"""
* { font-family: Sans; font-size: 14px; color: #dbe6f0; }
window, dialog, messagedialog { background-color: #151e27; color: #dbe6f0; }
headerbar {
    background-color: #101820; color: #edf4fa;
    background-image: none; border: 0; border-bottom: 1px solid #2b3b49;
}
headerbar label { color: #edf4fa; font-size: 15px; font-weight: 600; }
notebook { background-color: #151e27; }
notebook > header {
    background-color: #101820; border: 0;
    border-bottom: 1px solid #344654; padding: 6px 10px 0 10px;
}
notebook > header tab {
    background-color: #243440; border: 1px solid #344957;
    border-bottom: 0; border-radius: 8px 8px 0 0;
    padding: 10px 18px; margin-right: 4px;
}
notebook > header tab:hover { background-color: #304554; }
notebook > header tab label { color: #b8c8d6; font-size: 14px; font-weight: 600; }
notebook > header tab:checked { background-color: #176d69; border-color: #258f87; }
notebook > header tab:checked label { color: #ffffff; }
.page { background-color: #151e27; }
.card {
    background-color: #202c37; border: 1px solid #344654;
    border-radius: 10px; padding: 13px;
}
.card:hover { border-color: #466174; }
.metric-value { font-size: 25px; font-weight: 800; color: #f0f5fa; }
.metric-label { font-size: 12px; font-weight: 600; color: #a9bac9; }
.section-title { font-size: 18px; font-weight: 800; color: #e8f0f6; }
.body-copy { font-size: 13px; color: #b8c7d4; }
.system-info {
    background-color: #202f3b; border: 1px solid #354b5b;
    border-radius: 9px; padding: 12px; color: #d6e2ec;
    font-size: 13px; font-weight: 600;
}
.warning-panel {
    background-color: #392d1d; border: 1px solid #80602f;
    border-radius: 9px; padding: 12px; color: #f1d7a8; font-weight: 700;
}
.restart-banner { background-color: #392d1d; border-bottom: 1px solid #80602f; padding: 8px 16px; }
.restart-banner label { color: #f1d7a8; font-weight: 700; }
.footer-panel { background-color: #101820; border-top: 1px solid #30414f; padding: 10px 16px; }
.footer-panel label { color: #d2dee8; font-size: 13px; font-weight: 600; }
progressbar { min-height: 20px; }
progressbar trough {
    background-color: #263744; border: 1px solid #3b5262;
    border-radius: 7px; min-height: 18px;
}
progressbar progress { background-color: #2868a6; border-radius: 6px; min-height: 18px; }
.progress-text { color: #f4fbff; font-size: 11px; font-weight: 800; }
.scroll-hint {
    background-color: #263744; color: #f4fbff; border: 1px solid #4f6a7d;
    border-radius: 7px; padding: 2px 9px; margin: 0 4px; font-size: 12px; font-weight: 700;
}
.scroll-hint:hover { background-color: #354b5a; border-color: #587183; }
button {
    background-image: none; background-color: #293945; color: #e1eaf2;
    border: 1px solid #435867; border-radius: 7px;
    padding: 8px 13px; font-weight: 600;
}
button:hover { background-color: #354b5a; color: #ffffff; border-color: #587183; }
button:active { background-color: #1d5553; border-color: #258f87; }
button:focus { border-color: #35b9ad; }
button:disabled { background-color: #202a33; color: #718391; border-color: #303e49; }
button.suggested-action {
    background-image: none; background-color: #167c75;
    color: #ffffff; border-color: #23988e; font-weight: 700;
}
button.suggested-action:hover { background-color: #1a9187; color: #ffffff; }
button.suggested-action:active { background-color: #12645f; }
button.suggested-action:disabled {
    background-color: #202a33; color: #718391; border-color: #303e49;
}
button.destructive-action { background-color: #8c3e43; color: #ffffff; border-color: #a95459; }
entry {
    background-color: #1b2731; color: #e2ebf3;
    border: 1px solid #405564; border-radius: 6px; padding: 7px;
}
entry:focus { border-color: #2aa69c; }
entry:disabled { background-color: #202a33; color: #7d8d9a; }
entry selection, textview selection { background-color: #176d69; color: #ffffff; }
combobox { background-color: #1f2d38; color: #e1eaf2; border: 1px solid #405564; border-radius: 6px; }
combobox button { background-color: #293945; color: #e1eaf2; border: 1px solid #435867; }
combobox button:hover { background-color: #354b5a; }
combobox arrow { color: #b9cbd8; }
combobox cellview { background-color: #1f2d38; color: #e1eaf2; }
combobox window, combobox treeview, menu { background-color: #202c37; color: #e1eaf2; }
combobox treeview row, menuitem {
    background-color: #202c37; color: #e1eaf2; padding: 7px 10px;
}
combobox treeview row:selected, menuitem:hover, menuitem:active {
    background-color: #176d69; color: #ffffff;
}
combobox treeview row:selected label, menuitem label { color: #e1eaf2; }
combobox treeview row:selected label, menuitem:hover label, menuitem:active label { color: #ffffff; }
frame { border: 1px solid #3a4d5c; border-radius: 7px; }
frame > label { color: #dce7f0; font-size: 13px; font-weight: 700; }
checkbutton { color: #d7e2eb; font-size: 13px; font-weight: 600; }
checkbutton label { color: #d7e2eb; }
checkbutton:disabled, checkbutton:disabled label { color: #718391; }
checkbutton check {
    background-color: #1c2933; border: 1px solid #536a7a;
    border-radius: 4px; min-width: 15px; min-height: 15px;
}
checkbutton check:checked {
    background-color: #167c75; border-color: #35b9ad; color: #ffffff;
}
textview { background-color: #1b2731; color: #d6e1ea; }
textview text { background-color: #1b2731; color: #d6e1ea; }
.log-panel {
    background-color: #1b2731; color: #d6e1ea;
    border: 1px solid #354957; border-radius: 8px;
}
treeview { background-color: #1b2731; color: #dce6ef; }
treeview.view { background-color: #1b2731; color: #dce6ef; }
treeview.overview-table { background-color: #1d2a35; color: #dce6ef; }
treeview.overview-table row { padding: 2px 4px; min-height: 28px; }
treeview.overview-table row:nth-child(even) { background-color: #202f3a; }
treeview.overview-table row:selected { background-color: #176d69; color: #ffffff; }
treeview.overview-table header button {
    background-color: #283946; color: #dce7ef;
    border: 1px solid #3e5361; padding: 5px 7px; font-weight: 700;
}
treeview.overview-table header button:hover { background-color: #354b5a; }
scrolledwindow { background-color: transparent; border: 0; }
viewport { background-color: #151e27; }
flowbox, .estimation-grid { background-color: #151e27; }
.estimation-grid flowboxchild { background-color: #151e27; padding: 0; }
scrollbar { background-color: #18232c; }
scrollbar slider { background-color: #526a7b; min-width: 12px; min-height: 12px; border-radius: 6px; }
scrollbar slider:hover { background-color: #6c8799; }
tooltip {
    background-color: #263744; color: #edf4fa;
    border: 1px solid #4b6577; border-radius: 6px; padding: 5px;
}
tooltip label { color: #edf4fa; }
label:link, label link { color: #54c8bd; }
label:visited { color: #a9a0db; }
separator { background-color: #354957; }
"""

def plain(text):
    """Text GTK accepts: a file name that is not valid UTF-8 is shown with its odd bytes escaped."""
    return str(text).encode("utf-8", "backslashreplace").decode("utf-8")


def grouped(value):
    """Whole number with its thousands separated (“45,903”)."""
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = 0
    return f"{number:,}"


def gpu_from_lspci(lines):
    """Graphics controllers of an “lspci -nnk” output.

    With -nn, lspci inserts the class code before the colon (“VGA compatible
    controller [0300]: …”): looking for “VGA compatible controller:” would
    never find anything.
    """
    found = []
    for line in lines or []:
        match = re.search(
            r"(?:VGA compatible controller|3D controller|Display controller)"
            r"(?:\s*\[[0-9a-fA-F]{4}\])?\s*:\s*(.+)$", str(line))
        if not match:
            continue
        name = re.sub(r"\s*\[[0-9a-fA-F]{4}:[0-9a-fA-F]{4}\]", "", match.group(1))
        name = re.sub(r"\s*\(rev [0-9a-fA-F]+\)", "", name).strip()
        if name and name not in found:
            found.append(name)
    return " + ".join(found) or "not identified"


class MainWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title=f"Mint Migration Manager v{APP_VERSION}")
        self.set_border_width(0)
        self.report = None
        self.plan = None
        self.inventory_cache = None
        self.inventory_store = InventoryStore(INVENTORY_DATABASE)
        self._analysis_timestamp = ""
        self._analysis_updated_this_session = False
        self._destination_space_path = ""
        self._destination_free_bytes = None
        self._destination_filesystem = ""
        self.preferences = self._load_preferences()
        self.destination = self.preferences.get("destination", "")
        self.compression_profile = self.preferences.get("compression_profile", "standard")
        self.busy = False
        self.backup_control = None
        self._open_applications_accepted = set()
        self.close_when_done = False
        self.cleanup_analysis = None
        self.cleanup_running = False
        self._not_included_pending = False
        self._restore_geometry()
        self._build()
        self.connect("delete-event", self._close_requested)
        # Background measures (Timeshift du) never outlive the window.
        self.connect("destroy", lambda *_: engine.stop_background_measures())
        self.connect("destroy", Gtk.main_quit)
        self.log("Application started. No system setting was changed.")
        if "--test-update" not in sys.argv:
            self.load_saved_analysis()

    def _load_preferences(self):
        try:
            data=json.loads(PREFERENCES_FILE.read_text(encoding="utf-8"))
        except (OSError,ValueError,TypeError):
            data={}
        destination=data.get("destination","")
        if not isinstance(destination,str):
            destination=""
        profile=data.get("compression_profile","standard")
        if profile not in engine.COMPRESSION_PROFILES:
            profile="standard"
        return {"destination":destination,"compression_profile":profile}

    def _save_preferences(self):
        profile=(self.selected_compression_profile()
                 if getattr(self,"compression_combo",None) else self.compression_profile)
        self.preferences={
            "destination":str(self.destination or ""),
            "compression_profile":profile,
        }
        try:
            STATE_DIR.mkdir(parents=True,exist_ok=True)
            PREFERENCES_FILE.write_text(
                json.dumps(self.preferences,ensure_ascii=False,indent=2)+"\n",
                encoding="utf-8"
            )
        except OSError as exc:
            self.log(f"The local preferences cannot be saved: {exc}")

    def _restore_geometry(self):
        width, height, x, y, maximized = 1180, 700, -1, -1, False
        try:
            d = json.loads(WINDOW_STATE.read_text(encoding="utf-8"))
            width = max(950, int(d.get("width", width)))
            height = max(680, int(d.get("height", height)))
            x, y = int(d.get("x", -1)), int(d.get("y", -1))
            maximized = bool(d.get("maximized", False))
        except Exception: pass
        self.set_default_size(width, height)
        if x >= 0 and y >= 0: self.move(x, y)
        else: self.set_position(Gtk.WindowPosition.CENTER)
        self.was_maximized = maximized
        # The application always opens on Create package; old saved tab values are ignored.
        self.saved_tab = 0

    def _save_geometry(self, *_):
        self._save_preferences()
        try:
            if self.is_maximized():
                width, height = self.get_size()
                x, y = self.get_position()
                maximized = True
            else:
                width, height = self.get_size()
                x, y = self.get_position()
                maximized = False
            WINDOW_STATE.parent.mkdir(parents=True, exist_ok=True)
            WINDOW_STATE.write_text(json.dumps({
                "width": width, "height": height, "x": x, "y": y,
                "maximized": maximized
            }, indent=2), encoding="utf-8")
        except Exception: pass
        return False

    def _ask(self, title, body, accept, refuse, warning=False, info=False):
        """Two choices; closing the question means the harmless one."""
        dialog = Gtk.MessageDialog(
            transient_for=self, flags=Gtk.DialogFlags.MODAL,
            message_type=(Gtk.MessageType.WARNING if warning else Gtk.MessageType.INFO if info
                          else Gtk.MessageType.QUESTION),
            buttons=Gtk.ButtonsType.NONE, text=title,
        )
        dialog.format_secondary_text(body)
        dialog.add_button(refuse, Gtk.ResponseType.CANCEL)
        dialog.add_button(accept, Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def _close_requested(self, *_):
        """Ask before leaving work half done; True keeps the window open."""
        self._save_geometry()
        if not self.busy or self.close_when_done:
            return self.busy
        if self.backup_control:
            question = ("A package is being created.",
                        "Closing now cancels the creation: the incomplete file is deleted and the stopped "
                        "Docker containers are started again. The window closes afterwards.",
                        "Cancel the creation and close", "Continue the creation")
        elif self.cleanup_running:
            question = ("A cleanup is in progress.",
                        "It cannot be interrupted cleanly. The window can close as soon as it is finished.",
                        "Close at the end", "Keep the window")
        else:
            question = ("An operation is in progress.",
                        "Closing now interrupts it. No personal data is changed.",
                        "Close", "Wait")
        if not self._ask(*question):
            return True
        if self.backup_control:
            self.close_when_done = True
            self._cancel_backup_now()
            return True
        if self.cleanup_running:
            self.close_when_done = True
            return True
        return False

    def _finish_close(self):
        """Close now if the user asked for it while something was running."""
        if self.close_when_done:
            self.destroy()
        return self.close_when_done

    def _page_switched(self, notebook, page, page_num):
        GLib.idle_add(self._save_geometry)
        self._update_backup_scroll_hint(current_page=page_num)
        return False

    def _build(self):
        settings = Gtk.Settings.get_default()
        if settings is not None:
            settings.set_property("gtk-application-prefer-dark-theme", True)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(outer)

        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.props.title = f"Mint Migration Manager v{APP_VERSION}"
        # No subtitle or leading icon: retain the desktop's normal headerbar height.
        self.set_titlebar(header)

        # Shown after an update is installed, until the application restarts.
        self.restart_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.restart_bar.get_style_context().add_class("restart-banner")
        self.restart_label = Gtk.Label(label="")
        self.restart_label.set_xalign(0)
        self.restart_label.set_line_wrap(True)
        self.restart_bar.pack_start(self.restart_label, True, True, 0)
        self.restart_button = Gtk.Button(label="Restart now")
        self.restart_button.get_style_context().add_class("suggested-action")
        self.restart_button.connect("clicked", lambda *_: self.restart_application())
        self.restart_bar.pack_end(self.restart_button, False, False, 0)
        self.restart_bar.set_no_show_all(True)
        outer.pack_start(self.restart_bar, False, False, 0)

        self.notebook = Gtk.Notebook()
        self.notebook.set_scrollable(True)
        self.notebook.append_page(self._build_backup(), Gtk.Label(label="Create a package"))
        self.notebook.append_page(self._build_cleanup(), Gtk.Label(label="Cleanup"))
        self.notebook.append_page(self._build_information(), Gtk.Label(label="Information"))
        self.notebook.append_page(self._build_activity(), Gtk.Label(label="Activity log"))
        self.notebook.append_page(self._build_maintenance(), Gtk.Label(label="Version"))
        self.notebook.set_current_page(0)
        self.notebook.set_action_widget(self.backup_scroll_hint, Gtk.PackType.END)
        self.notebook.connect("switch-page", self._page_switched)
        outer.pack_start(self.notebook, True, True, 0)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        footer.get_style_context().add_class("footer-panel")
        self.status = Gtk.Label(label="Ready")
        self.status.set_xalign(0)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        self.status.set_max_width_chars(42)
        self.status.set_tooltip_text("Ready")
        footer.pack_start(self.status, False, False, 0)
        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(False)
        self.progress.set_fraction(0)
        progress_overlay = Gtk.Overlay()
        progress_overlay.add(self.progress)
        self.progress_text = Gtk.Label(label="")
        self.progress_text.get_style_context().add_class("progress-text")
        self.progress_text.set_halign(Gtk.Align.CENTER)
        self.progress_text.set_valign(Gtk.Align.CENTER)
        progress_overlay.add_overlay(self.progress_text)
        progress_overlay.set_overlay_pass_through(self.progress_text, True)
        progress_overlay.set_hexpand(True)
        footer.pack_start(progress_overlay, True, True, 0)
        outer.pack_end(footer, False, False, 0)
        if self.was_maximized:
            self.maximize()

    def _page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_border_width(14)
        box.get_style_context().add_class("page")
        return box

    def _title(self, value):
        label = Gtk.Label(label=value)
        label.set_xalign(0)
        label.get_style_context().add_class("section-title")
        return label

    def _info(self, value):
        label = Gtk.Label(label=value)
        label.set_xalign(0)
        label.set_line_wrap(True)
        # Informational paragraphs are not selectable: GTK otherwise keeps
        # their selection highlight visible when switching notebook tabs.
        label.get_style_context().add_class("body-copy")
        return label

    def _scroller(self, widget, height=160):
        sc = Gtk.ScrolledWindow()
        sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sc.set_min_content_height(height)
        sc.add(widget)
        return sc

    def _page_scroller(self, page):
        """A whole tab that can scroll on a small screen: its scroll bar is always drawn, not only on hover."""
        sc = self._scroller(page)
        sc.set_overlay_scrolling(False)
        return sc

    def _update_backup_scroll_hint(self, _adjustment=None, current_page=None):
        """Shown on “Create a package” while more than a row of the page is hidden below, until the
        page is scrolled for the first time."""
        adjustment = self.backup_scroller.get_vadjustment()
        if adjustment.get_value() > 0:
            self.backup_scroll_hint_dismissed = True
        notebook = getattr(self, "notebook", None)
        if current_page is None:
            current_page = notebook.get_current_page() if notebook is not None else 0
        hidden = adjustment.get_upper() - adjustment.get_page_size() - adjustment.get_value()
        self.backup_scroll_hint_wanted = current_page == 0 and not self.backup_scroll_hint_dismissed and hidden > 24
        # The adjustment changes while GTK lays the page out; showing the hint right then could
        # leave it unallocated (seen under xvfb at scale 2), so the change waits for the idle loop.
        if self.backup_scroll_hint_wanted != self.backup_scroll_hint.get_visible() \
                and not self.backup_scroll_hint_pending:
            self.backup_scroll_hint_pending = True
            GLib.idle_add(self._apply_backup_scroll_hint)

    def _scroll_to_backup_data(self, *_):
        """Scroll “Create a package” down to “Data to transfer”; the hint then goes away."""
        viewport = self.backup_scroller.get_child()
        page = viewport.get_child() if isinstance(viewport, Gtk.Viewport) else viewport
        # Coordinates in the page itself, not in the visible part of it: true whatever the scroll.
        position = self.backup_data_frame.translate_coordinates(page, 0, 0) if page is not None else None
        adjustment = self.backup_scroller.get_vadjustment()
        top = max(1, (position[1] if position else adjustment.get_upper()) - 6)
        adjustment.set_value(min(top, adjustment.get_upper() - adjustment.get_page_size()))

    def _apply_backup_scroll_hint(self):
        self.backup_scroll_hint_pending = False
        self.backup_scroll_hint.set_visible(self.backup_scroll_hint_wanted)
        return False

    def _card(self, title):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_size_request(160, 100)
        box.get_style_context().add_class("card")
        value = Gtk.Label(label="—")
        value.set_xalign(0)
        value.set_line_wrap(True)
        value.get_style_context().add_class("metric-value")
        label = Gtk.Label(label=title)
        label.set_xalign(0)
        label.get_style_context().add_class("metric-label")
        box.pack_start(value, True, True, 0)
        box.pack_start(label, False, False, 0)
        return box, value

    def _build_backup(self):
        page = self._page()

        # Source-machine information and the always-visible transfer totals.
        side_by_side = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

        self.system_info_model = Gtk.ListStore(str, str)
        self.system_info_rows = {}
        for key, label in (("system", "System"), ("cpu_ram", "CPU / RAM"),
                           ("gpu", "GPU"), ("analysis", "Last analysis")):
            self.system_info_rows[key] = len(self.system_info_model)
            self.system_info_model.append([label, "Analysis in progress…"])
        self.system_info_view = Gtk.TreeView(model=self.system_info_model)
        self.system_info_view.set_headers_visible(True)
        self.system_info_view.set_enable_search(False)
        self.system_info_view.set_grid_lines(Gtk.TreeViewGridLines.HORIZONTAL)
        self.system_info_view.get_selection().set_mode(Gtk.SelectionMode.NONE)
        self.system_info_view.set_hexpand(True)
        self.system_info_view.get_style_context().add_class("overview-table")
        key_renderer = Gtk.CellRendererText()
        key_renderer.set_property("xpad", 7)
        key_renderer.set_property("ypad", 3)
        key_renderer.set_property("weight", 600)
        key_column = Gtk.TreeViewColumn("Item", key_renderer, text=0)
        key_column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        key_column.set_fixed_width(SYSTEM_KEY_WIDTH)
        self.system_info_view.append_column(key_column)
        self.system_value_renderer = Gtk.CellRendererText()
        self.system_value_renderer.set_property("xpad", 7)
        self.system_value_renderer.set_property("ypad", 3)
        # Fixed width: computing the column again from its own allocation made
        # the table shrink at each layout pass, and GtkTreeView does not measure
        # again the height of the rows already displayed (host name, RAM and the
        # end of the GPU name were cut).
        self.system_value_renderer.set_property(
            "wrap-width", SYSTEM_DETAIL_WIDTH - 2 * 7)
        self.system_value_renderer.set_property("wrap-mode", Pango.WrapMode.WORD_CHAR)
        self.system_value_column = Gtk.TreeViewColumn(
            "Detail", self.system_value_renderer, text=1
        )
        self.system_value_column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        self.system_value_column.set_fixed_width(SYSTEM_DETAIL_WIDTH)
        self.system_info_view.append_column(self.system_value_column)
        system_scroller = Gtk.ScrolledWindow()
        system_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
        system_scroller.set_min_content_width(0)
        system_scroller.set_min_content_height(0)
        system_scroller.set_size_request(-1, 192)
        system_scroller.set_hexpand(True)
        system_scroller.set_vexpand(False)
        system_scroller.add(self.system_info_view)

        self.metrics_model = Gtk.ListStore(str, str, str)
        self.metric_rows = {}
        row_specs = [*engine.MIGRATION_OPTION_LABELS.items(), ("total", "TOTAL SELECTED")]
        for key, label in row_specs:
            self.metric_rows[key] = len(self.metrics_model)
            self.metrics_model.append([label, "—", "—"])
        self.metrics_view = Gtk.TreeView(model=self.metrics_model)
        self.metrics_view.set_headers_visible(True)
        self.metrics_view.set_enable_search(False)
        self.metrics_view.set_grid_lines(Gtk.TreeViewGridLines.HORIZONTAL)
        self.metrics_view.get_selection().set_mode(Gtk.SelectionMode.NONE)
        self.metrics_view.set_hexpand(True)
        self.metrics_view.get_style_context().add_class("overview-table")
        metric_name_renderer = Gtk.CellRendererText()
        metric_name_renderer.set_property("xpad", 7)
        metric_name_renderer.set_property("ypad", 3)
        metric_name_renderer.set_property("weight", 600)
        # Fixed base width, the column stretches with the window: setting it from
        # its own allocation prevented it from shrinking afterwards (table cut on
        # the right after an enlargement). 300 px are enough for the longest label
        # at the minimum width.
        metric_name_renderer.set_property("wrap-width", METRIC_NAME_WIDTH - 2 * 7)
        metric_name_renderer.set_property("wrap-mode", Pango.WrapMode.WORD_CHAR)
        metric_name_column = Gtk.TreeViewColumn("Item", metric_name_renderer, text=0)
        metric_name_column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        metric_name_column.set_fixed_width(METRIC_NAME_WIDTH)
        metric_name_column.set_expand(True)
        self.metric_name_renderer = metric_name_renderer
        self.metric_name_column = metric_name_column
        self.metrics_view.append_column(metric_name_column)
        count_renderer = Gtk.CellRendererText()
        count_renderer.set_property("xalign", 1.0)
        count_renderer.set_property("xpad", 7)
        count_renderer.set_property("ypad", 3)
        count_column = Gtk.TreeViewColumn("Number", count_renderer, text=1)
        count_column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        count_column.set_fixed_width(78)
        count_column.set_alignment(1.0)
        self.metrics_view.append_column(count_column)
        size_renderer = Gtk.CellRendererText()
        size_renderer.set_property("xalign", 1.0)
        size_renderer.set_property("xpad", 7)
        size_renderer.set_property("ypad", 3)
        size_column = Gtk.TreeViewColumn("Size", size_renderer, text=2)
        size_column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        size_column.set_fixed_width(106)
        size_column.set_alignment(1.0)
        self.metrics_view.append_column(size_column)
        self.metrics_scroller = Gtk.ScrolledWindow()
        self.metrics_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
        self.metrics_scroller.set_min_content_width(0)
        self.metrics_scroller.set_min_content_height(260)
        self.metrics_scroller.set_hexpand(True)
        self.metrics_scroller.add(self.metrics_view)

        left_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        left_panel.pack_start(system_scroller, False, False, 0)
        self.analysis_update_button = Gtk.Button(label="Update the analysis")
        self.analysis_update_button.get_style_context().add_class("suggested-action")
        self.analysis_update_button.connect("clicked", self.update_analysis)
        left_panel.pack_start(self.analysis_update_button, False, False, 0)

        left_panel.set_size_request(SYSTEM_KEY_WIDTH + SYSTEM_DETAIL_WIDTH, -1)
        side_by_side.pack_start(left_panel, False, True, 0)
        side_by_side.pack_start(self.metrics_scroller, True, True, 0)
        page.pack_start(side_by_side, False, False, 0)

        # Destination selector and free-space indicator share one compact row,
        # in the space left below the system table: the whole page then fits
        # in a 700-pixel window.
        destrow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.choose_destination_button = Gtk.Button(label="Choose the destination…")
        self.choose_destination_button.get_style_context().add_class("suggested-action")
        self.choose_destination_button.connect("clicked", self.choose_destination)
        destrow.pack_start(self.choose_destination_button, False, False, 0)
        self.dest_entry = Gtk.Entry()
        self.dest_entry.set_placeholder_text("No folder selected")
        self.dest_entry.set_editable(False)
        self.dest_entry.set_width_chars(8)
        self.dest_entry.set_hexpand(True)
        if self.destination:
            self.dest_entry.set_text(self.destination)
            self.dest_entry.set_tooltip_text(self.destination)
        destrow.pack_start(self.dest_entry, True, True, 0)
        self.destination_free_label = Gtk.Label(label="")
        self.destination_free_label.set_xalign(1)
        self.destination_free_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.destination_free_label.set_max_width_chars(24)
        self.destination_free_label.set_no_show_all(True)
        destrow.pack_end(self.destination_free_label, False, False, 0)
        left_panel.pack_start(destrow, False, False, 0)
        if self.destination:
            self._refresh_destination_space()

        frame = Gtk.Frame(label="Data to transfer")
        self.backup_data_frame = frame
        grid = Gtk.Grid()
        grid.set_border_width(10)
        grid.set_column_spacing(24)
        grid.set_row_spacing(6)
        self.options = {
            "personal_data": Gtk.CheckButton(label="Personal data and projects"),
            "include_downloads": Gtk.CheckButton(label="Downloads folder"),
            "other_home": Gtk.CheckButton(label="Other items of the home folder"),
            "theme_assets": Gtk.CheckButton(label="Themes, fonts and desktop settings"),
            "local_applications": Gtk.CheckButton(label="Applications without a reliable source"),
            "system_config": Gtk.CheckButton(label="System configuration"),
            "docker_images": Gtk.CheckButton(label="Docker: images, volumes, mounts"),
            "vm_disks": Gtk.CheckButton(label="Disks of the virtual machines"),
            "waydroid_data": Gtk.CheckButton(label="Waydroid data"),
        }
        tooltips = {
            "personal_data":
                "Personal folders, ~/Applications, configurations and data of the applications, browser and "
                "mail profiles, keys and histories. Close the browsers and the mail program before the "
                "creation, so that their databases are at rest. Unencrypted package.",
            "other_home":
                "Everything else in the home folder: no item is left out without being named in "
                "“Not included”. Contains for example the Wine prefixes.",
            "theme_assets":
                "Themes, icons, fonts, applets, Nemo actions and Cinnamon settings.",
            "system_config":
                "Settings files of /etc, read after the administrator authorisation: network and Wi-Fi, "
                "mounts, APT repositories and their keys, services, udev rules. The passwords they contain "
                "are copied in plain form. Never the passwords of the accounts nor the identity of the "
                "computer.",
            "docker_images":
                "Local Docker images (docker save), named volumes and mounts. An image can sometimes be "
                "downloaded again; a volume contains the persistent data.",
            "vm_disks":
                "Disks, UEFI NVRAM, software TPM state and base files of the virtual machines, with their "
                "guest system. Each VM must be shut off during the whole creation of the package.",
            "waydroid_data":
                "Local Waydroid environment: Android images and data, not only the list of the applications.",
            "local_applications":
                "Only the applications for which no reliable source was identified to install them again. "
                "The APT, Flatpak and Snap packages are installed again.",
        }
        for key, text in tooltips.items():
            self.options[key].set_tooltip_text(text)
        for option in self.options.values():
            option.set_active(True)
            option.connect("toggled", self.options_changed)
        for index, option in enumerate(self.options.values()):
            grid.attach(option, index % 3, index // 3, 1, 1)
        frame.add(grid)
        page.pack_start(frame, False, False, 0)

        # Always visible below the page, whatever the height of the window.
        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        actions.set_border_width(12)
        action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.backup_button = Gtk.Button(label="Create the unencrypted package")
        self.backup_button.get_style_context().add_class("suggested-action")
        self.backup_button.connect("clicked", self.start_backup)
        self.backup_button.set_sensitive(False)
        action_row.pack_start(self.backup_button, False, False, 0)
        self.cancel_backup_button = Gtk.Button(label="Cancel the creation")
        self.cancel_backup_button.get_style_context().add_class("destructive-action")
        self.cancel_backup_button.connect("clicked", self.cancel_backup)
        self.cancel_backup_button.set_no_show_all(True)
        action_row.pack_start(self.cancel_backup_button, False, False, 0)
        self.not_included_button = Gtk.Button()
        # Two lines at most, never wider than the room it has: what is really left out on the first,
        # what is left behind on purpose in small type below.
        self.not_included_label = Gtk.Label(label="Not included…")
        self.not_included_label.set_justify(Gtk.Justification.CENTER)
        self.not_included_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.not_included_label.set_max_width_chars(40)
        self.not_included_button.add(self.not_included_label)
        self.not_included_button.set_tooltip_text(
            "What the package would not contain with the ticked boxes: path, size and reason.")
        self.not_included_button.connect("clicked", self.show_not_included)
        self.not_included_button.set_sensitive(False)
        action_row.pack_start(self.not_included_button, False, False, 0)
        self.compression_combo = Gtk.ComboBoxText()
        self.compression_combo.append("standard", "Standard — Zstandard")
        self.compression_combo.append("high", "High — XZ")
        self.compression_combo.append("very_high", "Very high — XZ (slower)")
        self.compression_combo.set_active_id(self.compression_profile)
        self.compression_combo.connect("changed", self.compression_changed)
        action_row.pack_end(self.compression_combo, False, False, 0)
        action_row.pack_end(Gtk.Label(label="Compression:"), False, False, 0)
        actions.pack_start(action_row, False, False, 0)
        self.backup_result = self._info("Initial analysis in progress…")
        self.backup_result.set_lines(3)
        self.backup_result.set_ellipsize(Pango.EllipsizeMode.END)
        actions.pack_start(self.backup_result, False, False, 0)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.get_style_context().add_class("page")
        # On a small screen (1024×600) the categories are below the fold: the scroll bar is always
        # drawn, and a hint in the free end of the tab row, above the scroll bar, says the page goes
        # on below. It takes no height from the page and lies over no field (_build places it).
        # It goes away for good once the page has been scrolled.
        self.backup_scroller = self._page_scroller(page)
        # A button: a click brings “Data to transfer” into view.
        self.backup_scroll_hint = Gtk.Button(label="▼ More of the page below")
        self.backup_scroll_hint.set_relief(Gtk.ReliefStyle.NONE)
        self.backup_scroll_hint.set_tooltip_text("Go to “Data to transfer”, further down the page.")
        self.backup_scroll_hint.get_style_context().add_class("scroll-hint")
        self.backup_scroll_hint.connect("clicked", self._scroll_to_backup_data)
        self.backup_scroll_hint.set_valign(Gtk.Align.CENTER)
        self.backup_scroll_hint.set_no_show_all(True)
        self.backup_scroll_hint_dismissed = False
        self.backup_scroll_hint_wanted = False
        self.backup_scroll_hint_pending = False
        adjustment = self.backup_scroller.get_vadjustment()
        for signal in ("changed", "value-changed"):
            adjustment.connect(signal, self._update_backup_scroll_hint)
        outer.pack_start(self.backup_scroller, True, True, 0)
        outer.pack_start(actions, False, False, 0)
        return outer

    def _build_cleanup(self):
        page = self._page()
        page.pack_start(self._title("System cleanup"), False, False, 0)
        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.cleanup_analyse_button = Gtk.Button(label="Analyse")
        self.cleanup_analyse_button.get_style_context().add_class("suggested-action")
        self.cleanup_analyse_button.connect("clicked", self.analyse_cleanup)
        buttons.pack_start(self.cleanup_analyse_button, False, False, 0)
        self.cleanup_button = Gtk.Button(label="Clean the selection")
        self.cleanup_button.connect("clicked", self.start_cleanup)
        self.cleanup_button.set_sensitive(False)
        buttons.pack_start(self.cleanup_button, False, False, 0)
        self.cleanup_detail_button = Gtk.Button(label="Details of the line…")
        self.cleanup_detail_button.connect("clicked", self.show_cleanup_detail)
        self.cleanup_detail_button.set_sensitive(False)
        buttons.pack_start(self.cleanup_detail_button, False, False, 0)
        self.cleanup_total_label = Gtk.Label(label="")
        self.cleanup_total_label.set_xalign(1)
        buttons.pack_end(self.cleanup_total_label, False, False, 0)
        page.pack_start(buttons, False, False, 0)
        self.cleanup_summary = self._info(
            "“Analyse” measures what can be deleted, without changing anything. You then choose the lines.")
        page.pack_start(self.cleanup_summary, False, False, 0)

        self.cleanup_model = Gtk.ListStore(bool, str, str, str, str, bool, int)
        self.cleanup_view = Gtk.TreeView(model=self.cleanup_model)
        self.cleanup_view.set_headers_visible(True)
        self.cleanup_view.set_enable_search(False)
        self.cleanup_view.set_grid_lines(Gtk.TreeViewGridLines.HORIZONTAL)
        self.cleanup_view.set_tooltip_column(STATE)
        self.cleanup_view.get_style_context().add_class("overview-table")
        self.cleanup_view.get_selection().connect("changed", self._cleanup_row_selected)
        self.cleanup_view.connect("row-activated", self.show_cleanup_detail)
        tick_renderer = Gtk.CellRendererToggle()
        tick_renderer.connect("toggled", self._cleanup_toggled)
        tick_column = Gtk.TreeViewColumn(
            "", tick_renderer, active=TICKED, activatable=SELECTABLE, sensitive=SELECTABLE)
        tick_column.set_min_width(38)
        self.cleanup_view.append_column(tick_column)
        self.cleanup_columns = {}
        for title, column, width, align in (("Item", LABEL, 330, 0.0), ("Space (MB)", SIZE, 130, 1.0),
                                            ("State", STATE, 200, 0.0)):
            renderer = Gtk.CellRendererText()
            renderer.set_property("xpad", 8)
            renderer.set_property("ypad", 3)
            renderer.set_property("xalign", align)
            renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            view_column = Gtk.TreeViewColumn(title, renderer, text=column, weight=WEIGHT)
            view_column.set_min_width(width)
            view_column.set_alignment(align)
            view_column.set_expand(column == STATE)
            self.cleanup_view.append_column(view_column)
            self.cleanup_columns[column] = view_column
        # Grows with the window; this minimum lets the whole window fit a 1024×600 screen and its panel.
        page.pack_start(self._scroller(self.cleanup_view, 110), True, True, 0)

        page.pack_start(self._title("How the cleanup works"), False, False, 0)
        cleanup_info_view = Gtk.TextView()
        cleanup_info_view.set_editable(False)
        cleanup_info_view.set_cursor_visible(False)
        cleanup_info_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        cleanup_info_view.get_style_context().add_class("log-panel")
        cleanup_info_buffer = cleanup_info_view.get_buffer()
        cleanup_info_buffer.create_tag(
            "cleanup-copy", foreground="#c4d2de",
            left_margin=10, right_margin=10,
            pixels_above_lines=2, pixels_below_lines=5,
        )
        cleanup_info_paragraphs = (
            "1. “Analyse” deletes nothing and asks for no password. “Clean the selection” asks for a "
            "confirmation, then for one administrator authorisation at most, for the system lines. An "
            "unticked line is not touched. A skipped or cancelled line is shown as such.",
            "2. BleachBit is started with --preset: it follows the boxes saved in its own profile, the user "
            "profile for the first line, the root profile for the administrator line. Mint Migration Manager "
            "never changes these choices. According to them, BleachBit may empty the trash and erase "
            "histories, cookies or passwords: the confirmation names them.",
            "3. Google Chrome is protected. If a box of BleachBit would erase its passwords, cookies, sessions "
            "or site data, the BleachBit line is not started and the boxes to untick are named. The check is "
            "made again just before the cleanup.",
            "4. An open application protects its files: BleachBit leaves it aside, and its own lines wait. "
            "Close it, then run the analysis again.",
            "5. Old kernels: only the headers, tools and modules of a version whose kernel is no longer "
            "installed, never the kernel in use. APT simulates the removal; if it had to touch another "
            "package, nothing is removed.",
            "6. Flatpak: uninstall --unused removes the components that have become useless; --delete-data is "
            "never used. The data of uninstalled Flatpak applications is a separate, unticked line.",
            "7. Other caches: Mesa shaders (~/.cache/mesa_shader_cache) and Qt shaders "
            "(~/.cache/qtshadercache-*), npm (~/.npm/_cacache, unused ~/.npm/_npx tools, logs older than "
            "30 days), PaddleX (~/.paddlex/temp), offline copies of the web sites of Chrome and Chromium, "
            "leftovers of VS Code, old inventories of the application. Symbolic links are never followed. "
            "The PaddleX models, the Waydroid data and Docker are not touched.",
            "8. The sizes are in MB and measure the disk space given back. What BleachBit already counts is "
            "not added twice to the total.",
        )
        for paragraph in cleanup_info_paragraphs:
            cleanup_info_buffer.insert_with_tags_by_name(
                cleanup_info_buffer.get_end_iter(), paragraph + "\n", "cleanup-copy"
            )
        page.pack_start(self._scroller(cleanup_info_view, 90), False, True, 0)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.get_style_context().add_class("page")
        outer.pack_start(page, True, True, 0)
        return outer

    # ---------------------------------------------------------------- cleanup

    @staticmethod
    def _format_cleaned_megabytes(byte_count):
        return f"{max(0, int(byte_count or 0)) / (1024 ** 2):,.1f} MB"

    def _cleanup_items(self):
        return {item["id"]: item for item in (self.cleanup_analysis or {}).get("items", [])}

    def _cleanup_selection(self):
        return [row[IDENTITY] for row in self.cleanup_model if row[TICKED]]

    def _cleanup_toggled(self, _renderer, path):
        if not self.busy and self.cleanup_model[path][SELECTABLE]:
            self.cleanup_model[path][TICKED] = not self.cleanup_model[path][TICKED]
            self._update_cleanup_total()

    def _update_cleanup_total(self):
        chosen = self._cleanup_selection()
        total, unknown = cleanup.selection_total(self._cleanup_items().values(), chosen)
        text = "Selection: " + self._format_cleaned_megabytes(total)
        if unknown:
            text += " + sizes known after the cleanup"
        self.cleanup_total_label.set_text(text if self.cleanup_analysis else "")
        self.cleanup_button.set_sensitive(bool(self.cleanup_analysis and chosen) and not self.busy)

    def _cleanup_row_selected(self, selection):
        _model, row = selection.get_selected()
        self.cleanup_detail_button.set_sensitive(row is not None)

    def show_cleanup_detail(self, *_):
        _model, row = self.cleanup_view.get_selection().get_selected()
        if row is None:
            return
        identity = self.cleanup_model[row][IDENTITY]
        item = self._cleanup_items().get(identity, {})
        parts = [self.cleanup_model[row][STATE], item.get("text", "")]
        if identity == cleanup.BLEACHBIT_USER and item.get("text"):
            parts.insert(1, "Folders concerned, the biggest first:")
        self._text_dialog(self.cleanup_model[row][LABEL], "\n\n".join(part for part in parts if part))

    def _text_dialog(self, title, text):
        dialog = Gtk.Dialog(title=title, transient_for=self, modal=True)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(820, 460)
        view = Gtk.TextView()
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_monospace(True)
        view.set_border_width(8)
        view.get_buffer().set_text(text)
        dialog.get_content_area().pack_start(self._scroller(view), True, True, 0)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def analyse_cleanup(self, *_args):
        """Measure every line in the background. Nothing is deleted."""
        if self.busy:
            return
        self.cleanup_analysis = None
        self.cleanup_model.clear()
        self._update_cleanup_total()
        self._set_busy(True, "Analysing the cleanup…")
        self.log("Cleanup analysis: nothing is deleted.")

        def worker():
            try:
                found = cleanup.analyse(lambda message: GLib.idle_add(self._cleanup_progress, message))
                GLib.idle_add(self._cleanup_analysed, found, None)
            except Exception as exc:
                GLib.idle_add(self._cleanup_analysed, None, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _cleanup_analysed(self, analysis, error):
        self._set_busy(False)
        if error:
            self.cleanup_summary.set_text("Analysis impossible: " + error)
            self.log("The cleanup analysis failed: " + error)
            self.message("Analyse impossible", error, True)
            return False
        self.cleanup_analysis = analysis
        self.cleanup_columns[SIZE].set_title("To be freed (MB)")
        for item in analysis["items"]:
            size = "after cleanup" if item["bytes"] is None else self._format_cleaned_megabytes(item["bytes"])
            if item["blocked"] and item["bytes"] is None:
                size = "—"
            state = "Not available: " + item["blocked"] if item["blocked"] else item["detail"]
            self.cleanup_model.append([item["ticked"], item["label"], size, state, item["id"],
                                       not item["blocked"], Pango.Weight.NORMAL])
        text = "Nothing was deleted. Untick what you want to keep, then “Clean the selection”."
        if analysis["running"]:
            text += (" Open applications, to be closed first for a complete cleanup: "
                     + ", ".join(analysis["running"]) + ".")
        self.cleanup_summary.set_text(text)
        self._update_cleanup_total()
        self.log("Cleanup analysis finished. " + self.cleanup_total_label.get_text() + ".")
        return False

    def _confirm_cleanup(self, chosen):
        items = self._cleanup_items()
        body = [self.cleanup_total_label.get_text() + ".", ""]
        body += ["• " + items[identity]["label"] + (f": {items[identity]['summary']}"
                                                    if items[identity].get("summary") else "")
                 for identity in chosen]
        if cleanup.BLEACHBIT_USER in chosen:
            choices = self.cleanup_analysis["choices"]
            if choices:
                body += ["", "According to your choices in BleachBit: " + "; ".join(choices) + "."]
            body.append("Google Chrome keeps its passwords, cookies and sessions.")
        if self.cleanup_analysis["running"]:
            body += ["", "Open at the moment, therefore left aside by BleachBit: "
                     + ", ".join(self.cleanup_analysis["running"]) + "."]
        if any(items[identity]["admin"] for identity in chosen):
            body += ["", "One administrator authorisation will be asked for."]
        return self._ask("Delete the selection for good?", "\n".join(body), "Clean", "Cancel", True)

    def start_cleanup(self, *_args):
        if self.busy:
            return
        if not self.cleanup_analysis:
            self.analyse_cleanup()
            return
        chosen = self._cleanup_selection()
        if not chosen or not self._confirm_cleanup(chosen):
            return
        analysis = self.cleanup_analysis
        for row in self.cleanup_model:
            row[SELECTABLE] = False
            row[SIZE] = "—"
            row[STATE] = "In progress…" if row[TICKED] else "Not selected"
        self.cleanup_columns[SIZE].set_title("Freed (MB)")
        self.cleanup_running = True
        self._set_busy(True, "Cleanup in progress…")
        self.log("Cleanup requested: " + ", ".join(row[LABEL] for row in self.cleanup_model if row[TICKED]) + ".")

        def progress(message):
            GLib.idle_add(self._cleanup_progress, message)

        def worker():
            try:
                result = cleanup.run_cleanup(progress=progress, selection=chosen, analysis=analysis)
                GLib.idle_add(self._cleanup_done, result, None)
            except Exception as exc:
                GLib.idle_add(self._cleanup_done, None, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _cleanup_progress(self, message):
        self.cleanup_summary.set_text(str(message))
        self.status.set_text(str(message))
        self.status.set_tooltip_text(str(message))
        self.log(str(message))
        return False

    def _cleanup_done(self, result, error):
        """Show, for each line, what really happened. Sizes and ticks need a new analysis."""
        self.cleanup_running = False
        self.cleanup_analysis = None
        self._set_busy(False)
        if self._finish_close():
            return False
        found = {row["id"]: row for row in (result or {}).get("rows", [])}
        lines, reasons = [], []
        for row in self.cleanup_model:
            if not row[TICKED]:
                continue
            outcome = found.get(row[IDENTITY], {"status": cleanup.FAILED, "bytes": 0,
                                                "detail": error or "No result received."})
            detail = str(outcome["detail"]).strip()
            first = detail.splitlines()[0] if detail else ""
            row[SIZE] = (self._format_cleaned_megabytes(outcome["bytes"])
                         if outcome["bytes"] or outcome["status"] == cleanup.DONE else "—")
            row[STATE] = outcome["status"].capitalize()
            if outcome["status"] == cleanup.DONE:
                lines.append(f"{row[LABEL]}: {outcome['status']}, {row[SIZE]}")
            else:
                lines.append(f"{row[LABEL]}: {outcome['status']}")
                if first not in reasons:
                    reasons.append(first)
            if first and not (outcome["status"] == cleanup.DONE and row[IDENTITY].startswith("bleachbit")):
                row[STATE] += " — " + first
            self.log(f"{row[LABEL]}: {outcome['status']}, {row[SIZE]}. {detail[-1200:]}")
        if reasons:
            lines += ["", *reasons]
        title = "Cleanup impossible" if error else result["title"]
        total = self._format_cleaned_megabytes(0 if error else result["total_bytes"])
        still_open = [] if error else result["running"]
        text = f"{title}. Total freed: {total}."
        if still_open:
            lines += ["", "Still open, therefore left aside by BleachBit: " + ", ".join(still_open) + "."]
            text += " To be closed, then done again: " + ", ".join(still_open) + "."
        self.cleanup_total_label.set_text("Total freed: " + total)
        self.cleanup_summary.set_text(text + " Run the analysis again for a new cleanup.")
        self.log(text)
        self.message(title, f"Space freed: {total}.\n\n" + "\n".join(lines),
                     bool(error) or not result["complete"])
        return False

    def _build_information(self):
        page = self._page()
        page.pack_start(self._title("About the migration"), False, False, 0)
        page.pack_start(self._info(
            "Mint Migration Manager rebuilds a new computer instead of cloning the old system. The "
            "applications are installed again from APT, Flatpak, Snap, npm, GitHub and their publishers; the "
            "compatible preferences of the desktop are put back separately."
        ), False, False, 0)
        page.pack_start(self._title("Data and settings"), False, False, 0)
        page.pack_start(self._info(
            "The table of the “Create a package” tab shows the files and the uncompressed size of the selected "
            "data. Each box updates the lines and the total at once from the inventory kept in memory: no new "
            "reading of the disk and no compression benchmark."
        ), False, False, 0)
        page.pack_start(self._info(
            f"The private analysis database is kept in {INVENTORY_DATABASE}. It contains the system/software "
            "profile and the metadata of the files (paths, sizes, identifiers and dates), not the content of "
            "the documents. When the program opens, the last analysis is loaded without a new scan. “Update "
            "the analysis” examines the selected folders again, reuses the unchanged metadata, counts the "
            "added/changed files again and removes those that have disappeared. The folders that cannot be "
            "read are reported and their old entries are kept as not checked. Reading the metadata remains "
            "necessary to detect additions, deletions and changes."
        ), False, False, 0)
        page.pack_start(self._info(
            "The date of the last analysis appears in the System table. Before the creation, if no update was "
            "made since the program was opened, it offers to update the analysis. If you agree, the creation "
            "follows automatically, but only if the free space of the destination is sufficient. “Cancel the "
            "creation” stops everything, deletes the incomplete file and starts the Docker containers again."
        ), False, False, 0)
        page.pack_start(self._title("Why some categories increase the size a lot"), False, False, 0)
        page.pack_start(self._info(
            "The Linux applications installed by APT/DPKG, Flatpak, Snap, pipx, npm, Cargo, VS Code and "
            "Ollama are described in the catalogue and installed again from their sources: their program "
            "folders are not copied into the package. The line “Local applications” only concerns the "
            "exceptions without a reliable source."
        ), False, False, 0)
        page.pack_start(self._info(
            "Docker groups two different things: the images (software layers that can often be downloaded "
            "again from a registry) and the volumes/mounts (persistent data of the application). The current "
            "selection saves both, including the images of stopped containers."
        ), False, False, 0)
        page.pack_start(self._info(
            "The disk of a virtual machine is a complete image of the guest system: operating system, "
            "applications installed in the VM and data. Installing the Linux applications of the host again "
            "does not replace it. Waydroid is also copied as a complete Android environment, not as a mere "
            "list of applications. These categories are the main possible causes of a large package."
        ), False, False, 0)
        page.pack_start(self._info(
            "All the settings of the desktop and of the GNOME/Cinnamon applications (dconf), the themes, icons, "
            "fonts, applets, extensions, Nemo actions, time zone and NTP synchronisation are exported "
            "separately. They are compared with the versions and schemas of the new computer before being "
            "applied again."
        ), False, False, 0)
        page.pack_start(self._title("Confidentiality"), False, False, 0)
        warning = Gtk.Label(label=(
            "WARNING — THE PACKAGE IS NOT ENCRYPTED. Everything that is ticked, including keys, saved "
            "passwords, browser sessions and Wi-Fi or network access, will be readable by anyone who has "
            "access to the medium."
        ))
        warning.set_xalign(0)
        warning.set_line_wrap(True)
        warning.get_style_context().add_class("warning-panel")
        page.pack_start(warning, False, False, 0)
        page.pack_start(self._title("What is not cloned"), False, False, 0)
        page.pack_start(self._info(
            "The home folder is taken whole, except what makes itself again: caches, dependencies of projects, "
            "Python environments, software installed again by its manager. The “Not included” button names each "
            "item left out, with its size and the reason; the same list is in the package. From /etc, only the "
            "useful settings are taken. /root, /opt, /usr/local, the other accounts and the other disks are "
            "not copied: they are reported in the same list."
        ), False, False, 0)
        page.pack_start(self._title("Restoration"), False, False, 0)
        page.pack_start(self._info(
            "The package is opened with RESTORE.sh. The only method is the reconstruction assisted by ChatGPT "
            "with Desktop Commander on the new computer: diagnosis of the target, plan by batches, explicit "
            "confirmation before the writes, prior backup and checks. This assistant plays no part in the "
            "analysis nor in the local creation of the archive; the restore menu checks whether it is already "
            "running, so as not to start a second instance."
        ), False, False, 0)
        return self._page_scroller(page)

    def _build_activity(self):
        page = self._page()
        page.pack_start(self._title("Result and coverage"), False, False, 0)
        self.coverage_label = self._info("The initial analysis starts when the program is loaded.")
        page.pack_start(self.coverage_label, False, False, 0)
        page.pack_start(self._title("Activity log"), False, False, 0)
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_cursor_visible(False)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_view.set_monospace(True)
        self.log_view.get_style_context().add_class("log-panel")
        self.log_buffer = self.log_view.get_buffer()
        page.pack_start(self._scroller(self.log_view, 300), True, True, 0)
        return self._page_scroller(page)


    def _update_migration_table(self, plan):
        if not plan:
            return
        rows = plan.get("rows", {})
        for key in engine.MIGRATION_OPTION_ORDER:
            item = rows.get(key, {})
            count = int(item.get("files", 0) or 0)
            unreadable = int(item.get("unreadable", 0) or 0)
            count_text = grouped(count)
            if unreadable:
                count_text = "≥ " + count_text
            self.metrics_model[self.metric_rows[key]][1] = count_text
            self.metrics_model[self.metric_rows[key]][2] = engine.human_bytes(
                int(item.get("bytes", 0) or 0)
            )
        total_count = grouped(plan.get('files', 0))
        if int(plan.get("unreadable", 0) or 0):
            total_count = "≥ " + total_count
        self.metrics_model[self.metric_rows["total"]][1] = total_count
        self.metrics_model[self.metric_rows["total"]][2] = engine.human_bytes(
            int(plan.get("bytes", 0) or 0)
        )
        self.backup_button.set_sensitive(
            bool(self.destination) and self.inventory_cache is not None and not self.busy
        )
        self._refresh_not_included()
        self._refresh_destination_space()

    def _refresh_destination_space(self, force=False):
        if not self.destination:
            self._destination_space_path = ""
            self._destination_free_bytes = None
            self._destination_filesystem = ""
            self.destination_free_label.hide()
            return
        if force or self._destination_space_path != self.destination:
            try:
                import shutil
                self._destination_free_bytes = shutil.disk_usage(self.destination).free
                self._destination_filesystem = engine.filesystem_type(self.destination)
                self._destination_space_path = self.destination
            except OSError:
                self._destination_free_bytes = None
                self._destination_filesystem = "unknown"
                self._destination_space_path = self.destination
        free = self._destination_free_bytes
        fstype = self._destination_filesystem or "unknown"
        if free is None:
            label = "Free: not available"
            tooltip = label
        else:
            required = int((self.plan or {}).get("required_free_bytes", 0) or 0)
            if fstype in engine.FAT32_FILESYSTEMS:
                status = "FAT32 not suitable"
                suffix = " · FAT32 not suitable"
            elif required and free < required:
                status = "not enough space"
                suffix = " · not enough"
            else:
                status = "available"
                suffix = ""
            # Same format as the selection table (“23.8 GB”).
            free_text = engine.human_bytes(free)
            label = f"Free: {free_text}{suffix}"
            tooltip = (
                f"Free space: {free_text}; file system: {fstype}; "
                f"careful need: {engine.human_bytes(required)}; "
                f"state: {status}."
            )
        self.destination_free_label.set_text(label)
        self.destination_free_label.set_tooltip_text(tooltip)
        self.destination_free_label.show()

    def _build_maintenance(self):
        page = self._page()
        page.pack_start(self._title("Version of the program"), False, False, 0)
        page.pack_start(self._info(
            "The analysis of the PC updates the private profile kept on this computer. The GitHub update only fetches the code of the application."
        ), False, False, 0)
        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.update_button = Gtk.Button(label="Check and install the GitHub updates")
        self.update_button.get_style_context().add_class("suggested-action")
        self.update_button.connect("clicked", self.update_from_github)
        buttons.pack_start(self.update_button, False, False, 0)
        page.pack_start(buttons, False, False, 0)
        page.pack_start(self._info(
            "This button compares this copy with GitHub and installs the new version if there is one. The result "
            "always says clearly what happened: update installed (versions before and after), already up to "
            "date, or update impossible with the reason. It never publishes anything, and files changed on this "
            "computer block the update, so that they are not overwritten. The new version is used after the "
            "application is restarted."
        ), False, False, 0)

        page.pack_start(self._title("Source repository"), False, False, 0)
        repo = Gtk.Label()
        repo.set_xalign(0)
        repo.set_use_markup(True)
        repo.set_markup('Source code on GitHub: <a href="' +
                        REPO_URL + '">' + REPO_URL + '</a>')
        page.pack_start(repo, False, False, 0)

        # Keep the development history separate from the live activity log.
        page.pack_start(self._title("Version history"), False, False, 0)
        history_view = Gtk.TextView()
        history_view.set_editable(False)
        history_view.set_cursor_visible(False)
        history_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        history_view.get_style_context().add_class("log-panel")
        history_buffer = history_view.get_buffer()
        history_buffer.create_tag(
            "history-version", foreground="#edf4fa", weight=800, scale=1.10,
            pixels_above_lines=13, pixels_below_lines=5,
        )
        history_buffer.create_tag(
            "history-bullet", foreground="#c4d2de",
            left_margin=16, pixels_above_lines=1, pixels_below_lines=3,
        )
        try:
            history = (ROOT / app_update.CHANGELOG).read_text(encoding="utf-8")
            for line in history.splitlines():
                stripped = line.strip()
                end = history_buffer.get_end_iter()
                if not stripped or stripped == "# Changelog":
                    continue
                if stripped.startswith("## Version "):
                    history_buffer.insert_with_tags_by_name(
                        end, stripped[3:].strip() + "\n", "history-version")
                elif stripped.startswith("- "):
                    history_buffer.insert_with_tags_by_name(
                        end, "• " + stripped[2:] + "\n", "history-bullet")
        except OSError:
            history_buffer.set_text("Version history not available.")
        page.pack_start(self._scroller(history_view, 300), True, True, 0)

        return self._page_scroller(page)

    def message(self, title, body, error=False):
        """Show a concise, modal result message for user-triggered operations."""
        if "--test-ui" in sys.argv:
            return
        dialog=Gtk.MessageDialog(
            transient_for=self,
            flags=Gtk.DialogFlags.MODAL,
            message_type=Gtk.MessageType.ERROR if error else Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK,
            text=plain(title),
        )
        dialog.format_secondary_text(plain(body))
        dialog.run()
        dialog.destroy()

    def log(self, message):
        stamp = datetime.now().strftime("%H:%M:%S")
        line = plain(f"[{stamp}] {message}\n")
        buffer = getattr(self, "log_buffer", None)
        if buffer:
            buffer.insert(buffer.get_start_iter(), line)
            if getattr(self, "log_view", None):
                self.log_view.scroll_to_iter(buffer.get_start_iter(), 0.0, False, 0.0, 0.0)

    def _set_busy(self, busy, message=""):
        self.busy = busy
        for widget in (
            getattr(self, "update_button", None),
            getattr(self, "analysis_update_button", None),
            getattr(self, "backup_button", None),
            getattr(self, "cleanup_analyse_button", None),
            getattr(self, "cleanup_button", None),
            getattr(self, "choose_destination_button", None),
            getattr(self, "compression_combo", None),
        ):
            if widget:
                widget.set_sensitive(not busy and (
                    widget is not self.backup_button or
                    (bool(self.destination) and self.inventory_cache is not None)
                ) and (widget is not self.cleanup_button or
                       bool(self.cleanup_analysis and self._cleanup_selection())))
        for option in getattr(self, "options", {}).values():
            option.set_sensitive(not busy)
        status_text = message if busy and message else "Ready"
        self.status.set_text(status_text)
        self.status.set_tooltip_text(status_text)
        if busy:
            self.progress.set_fraction(0)
            self.progress_text.set_text("0 %")
        else:
            self.progress.set_fraction(0)
            self.progress_text.set_text("")

    def _progress_update(self, message, fraction):
        self.status.set_text(message)
        self.status.set_tooltip_text(message)
        fraction = max(0.0, min(1.0, float(fraction)))
        self.progress.set_fraction(fraction)
        self.progress_text.set_text(f"{int(fraction * 100)} %")
        self.log(message)
        return False

    def load_saved_analysis(self):
        """Restore the last local inventory; scan only on the first run."""
        try:
            saved = self.inventory_store.load()
        except Exception as exc:
            saved = None
            self.log(f"Local analysis database unreadable: {exc}")
        if saved:
            self.log(
                "Previous analysis database loaded from SQLite. "
                "No new reading of the disk is started when the program opens."
            )
            self._scan_done(
                saved["report"], saved["inventory"], None, None,
                saved.get("metadata"), False, "cache",
            )
        else:
            self.log("No usable analysis database: first complete analysis.")
            self.refresh_scan()

    @staticmethod
    def _format_analysis_date(timestamp):
        if not timestamp:
            return "Unknown"
        try:
            value = datetime.fromisoformat(str(timestamp))
            if value.tzinfo is None:
                value = value.astimezone()
            return value.astimezone().strftime("%Y-%m-%d at %H:%M")
        except (TypeError, ValueError, OverflowError):
            return str(timestamp)

    def _unsaved_analysis(self, inventory, error):
        """The analysis was made: a full disk, or a database held by another window, is said in the log
        and does not turn it into a failure."""
        GLib.idle_add(self.log, f"Analysis done, but not saved for the next opening: {error}")
        return {"updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "generation": 0, "file_count": len(inventory.get("entries", [])), "delta": {}}

    def _write_profile(self, report, metadata):
        """Readable copy of the analysis, for this account only."""
        report["analysis_database"] = {key: value for key, value in metadata.items() if key != "database"}
        profile = STATE_DIR / "profile.json"
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(profile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        except OSError as exc:
            GLib.idle_add(self.log, f"Local profile not saved: {exc}")

    def _inventory_failures_text(self):
        """What the analysis could not find out: an unanswered question is not “nothing installed”."""
        failures = (self.report or {}).get("inventory_failures") or []
        if not failures:
            return ""
        return ("Incomplete analysis, without an answer for: "
                + "; ".join(f"{item['what']} ({item['tool']}: {item['error']})" for item in failures) + ".")

    def refresh_scan(self):
        """Create the first persistent inventory when no previous database exists."""
        if self.busy:
            return
        self._set_busy(True, "Initial analysis of the system and of the data…")
        started = datetime.now().astimezone()
        options = {key: widget.get_active() for key, widget in self.options.items()}
        self.log("Starting the first analysis of the PC.")

        def callback(message, fraction):
            GLib.idle_add(self._progress_update, message, fraction)

        def worker():
            try:
                report = engine.scan_system(callback)
                inventory = engine.build_migration_inventory(report, callback)
                plan = engine.summarize_migration_inventory(inventory, options, include_root_details=False)
                report["migration_options"] = dict(options)
                report["docker_size"] = inventory.get("docker_estimate", {})
                report["duration_seconds"] = round(
                    (datetime.now().astimezone() - started).total_seconds(), 1
                )
                try:
                    metadata = self.inventory_store.save(report, inventory)
                except (OSError, sqlite3.Error, OverflowError) as exc:
                    metadata = self._unsaved_analysis(inventory, exc)
                self._write_profile(report, metadata)
                GLib.idle_add(
                    self._scan_done, report, inventory, plan, None,
                    metadata, True, "initial",
                )
            except Exception as exc:
                GLib.idle_add(
                    self._scan_done, None, None, None, str(exc),
                    None, True, "initial",
                )
        threading.Thread(target=worker, daemon=True).start()

    def update_analysis(self, *_args, create_after=False):
        """Refresh software and filesystem metadata, reusing unchanged file records."""
        if self.busy:
            return
        previous_cache = self.inventory_cache
        options = {key: widget.get_active() for key, widget in self.options.items()}
        self._set_busy(True, "Incremental update of the analysis…")
        self.log("Update of the analysis requested: comparison with the local database.")

        def callback(message, fraction):
            GLib.idle_add(self._progress_update, message, fraction)

        def worker():
            try:
                report = engine.scan_system(callback)
                inventory = engine.build_migration_inventory(
                    report, callback, previous_cache=previous_cache
                )
                plan = engine.summarize_migration_inventory(inventory, options, include_root_details=False)
                report["migration_options"] = dict(options)
                report["docker_size"] = inventory.get("docker_estimate", {})
                try:
                    metadata = self.inventory_store.save(report, inventory)
                except (OSError, sqlite3.Error, OverflowError) as exc:
                    metadata = self._unsaved_analysis(inventory, exc)
                self._write_profile(report, metadata)
                GLib.idle_add(
                    self._scan_done, report, inventory, plan, None,
                    metadata, True, "update", create_after,
                )
            except Exception as exc:
                GLib.idle_add(
                    self._scan_done, None, None, None, str(exc),
                    None, True, "update", False,
                )
        threading.Thread(target=worker, daemon=True).start()

    def _scan_done(
        self, report, inventory, plan, error, metadata=None,
        fresh=True, source="initial", create_after=False,
    ):
        self._set_busy(False)
        if error:
            self.log("The analysis FAILED: " + error)
            self.coverage_label.set_text("The analysis failed: " + error)
            self.backup_result.set_text("Analyse impossible.")
            if create_after:
                self.message(
                    "Update impossible",
                    "The package was not created, because the analysis made beforehand failed.\n\n" + error,
                    True,
                )
            elif "--test-ui" not in sys.argv:
                self.message("Analyse impossible", error, True)
            if "--test-ui" in sys.argv:
                GLib.timeout_add(500, self._capture_ui_smoke)
            return False

        self.report = report
        self.inventory_cache = inventory
        metadata = metadata or report.get("analysis_database", {})
        self._analysis_timestamp = str(metadata.get("updated_at", "")) if metadata else ""
        self._analysis_updated_this_session = bool(fresh)
        if isinstance(report, dict) and metadata:
            report["analysis_database"] = {key: value for key, value in metadata.items() if key != "database"}
        options = {key: widget.get_active() for key, widget in self.options.items()}
        self.plan = engine.summarize_migration_inventory(inventory, options, include_root_details=False)
        summary = report.get("summary", {})
        system = report.get("system", {})
        cpu_model = next(
            (line.split(":", 1)[1].strip() for line in system.get("cpu", [])
             if line.strip().startswith("Model name:")),
            "not identified",
        )
        gpu = gpu_from_lspci(system.get("gpu_pci", []))
        mem_line = next(
            (line for line in system.get("memory", [])
             if line.strip().startswith("Mem:")),
            "",
        )
        mem_value = ""
        if mem_line:
            fields = mem_line.split()
            if len(fields) > 1:
                try:
                    mem_value = engine.human_bytes(int(fields[1]))
                except ValueError:
                    pass
        self.system_info_model[self.system_info_rows["system"]][1] = (
            f"{system.get('distribution', 'Linux')} · kernel {system.get('kernel', '?')} · "
            f"{system.get('architecture', '?')} · {system.get('hostname', '?')}"
        )
        self.system_info_model[self.system_info_rows["cpu_ram"]][1] = (
            f"{cpu_model} · RAM: {mem_value or 'see the profile'}"
        )
        self.system_info_model[self.system_info_rows["gpu"]][1] = gpu
        displayed_date = self._format_analysis_date(self._analysis_timestamp)
        self.system_info_model[self.system_info_rows["analysis"]][1] = displayed_date
        self._update_migration_table(self.plan)

        delta = metadata.get("delta", {}) if metadata else {}
        if source == "cache":
            status = (
                f"Local database loaded ({displayed_date}). "
                f"{grouped(len(inventory.get('entries', [])))} files already listed."
            )
            detail = (
                "Previous database loaded. Update the analysis before creating the package, to detect the "
                "files added, changed or deleted since the last time."
            )
            self.coverage_label.set_text(
                f"Local analysis database of {displayed_date} loaded. "
                f"{grouped(summary.get('dpkg_packages', 0))} DPKG packages, "
                f"{grouped(summary.get('apt_manual_packages', 0))} manual APT packages, "
                f"{grouped(summary.get('flatpak', 0))} Flatpak applications, "
                f"{grouped(len(inventory.get('entries', [])))} files listed. "
                "No new scan was made when the program opened."
            )
            self.log(status)
        elif source == "update":
            status = (
                f"Analysis updated: {grouped(delta.get('new', 0))} new, "
                f"{grouped(delta.get('changed', 0))} changed, {grouped(delta.get('removed', 0))} deleted, "
                f"{grouped(delta.get('unchanged', 0))} unchanged."
            )
            detail = status + f" Last analysis: {displayed_date}."
            self.coverage_label.set_text(
                f"{status} {len(inventory.get('stale_unverified', []))} files "
                "possibly kept because they could not be read."
            )
            self.log(status)
        else:
            status = (
                f"First analysis finished in {report.get('duration_seconds', 0):.1f} s."
            )
            detail = (
                f"{status} Local database created with {grouped(len(inventory.get('entries', [])))} files."
            )
            self.coverage_label.set_text(
                f"{status} {grouped(summary.get('dpkg_packages', 0))} DPKG packages, "
                f"{grouped(summary.get('apt_manual_packages', 0))} manual APT packages, "
                f"{grouped(summary.get('flatpak', 0))} Flatpak applications, "
                f"{grouped(len(inventory.get('entries', [])))} files measured."
            )
            self.log(detail)

        incomplete = plain(self._inventory_failures_text())
        if incomplete:
            detail = incomplete + "\n" + detail
            self.coverage_label.set_text(self.coverage_label.get_text() + "\n" + incomplete)
            self.log("ATTENTION — " + incomplete)
        self.backup_result.set_text(detail)
        self.analysis_update_button.set_sensitive(True)
        self.backup_button.set_sensitive(bool(self.destination))
        if create_after:
            self._continue_backup_after_update()
        elif "--test-ui" in sys.argv and not (source == "cache" and "--test-analysis-update" in sys.argv):
            GLib.timeout_add(500, self._capture_ui_smoke)
        return False

    def _capture_ui_smoke(self):
        """Emit a local, non-mutating GTK smoke report and capture a screenshot."""
        tabs=[]
        for index in range(self.notebook.get_n_pages()):
            child=self.notebook.get_nth_page(index)
            label=self.notebook.get_tab_label(child)
            tabs.append(label.get_text() if label else "")
        rows=[list(row) for row in self.metrics_model]
        toggle_smoke={}
        if "--test-ui" in sys.argv and self.inventory_cache is not None:
            personal=self.options["personal_data"]
            original=personal.get_active()
            original_total=tuple(
                self.metrics_model[self.metric_rows["total"]][column]
                for column in (1,2)
            )
            toggle_started_us = GLib.get_monotonic_time()
            personal.set_active(False)
            toggle_elapsed_ms = (GLib.get_monotonic_time() - toggle_started_us) / 1000.0
            disabled_row=tuple(
                self.metrics_model[self.metric_rows["personal_data"]][column]
                for column in (1,2)
            )
            disabled_total=tuple(
                self.metrics_model[self.metric_rows["total"]][column]
                for column in (1,2)
            )
            # The GTK "toggled" signal must recalculate before set_active returns.
            changed_synchronously=(
                disabled_row[0]=="0"
                and disabled_row[1] in {"0 B","0.0 B"}
                and disabled_total!=original_total
            )
            personal.set_active(original)
            restored_rows=[list(row) for row in self.metrics_model]
            toggle_smoke={
                "disabled_row":disabled_row,
                "total_changed":disabled_total!=original_total,
                "synchronous":changed_synchronously,
                "elapsed_ms":round(toggle_elapsed_ms, 3),
                "restored":restored_rows==rows,
                "all_options_restored":all(widget.get_active()
                                           for widget in self.options.values()),
            }
        header=self.get_titlebar()
        header_height=0
        if header is not None:
            minimum,natural=header.get_preferred_height()
            header_height=natural
        screenshot=""
        try:
            window=self.get_window()
            allocation=self.get_allocation()
            if window is not None and allocation.width>0 and allocation.height>0:
                pixbuf=Gdk.pixbuf_get_from_window(
                    window,0,0,allocation.width,allocation.height
                )
                if pixbuf is not None:
                    screenshot="/tmp/mint-migration-manager-ui.png"
                    pixbuf.savev(screenshot,"png",[],[])
        except Exception as exc:
            screenshot="capture error: "+str(exc)
        report={
            "title":self.get_title(),
            "tabs":tabs,
            "current_tab":self.notebook.get_current_page(),
            "coverage_text":self.coverage_label.get_text(),
            "backup_result":self.backup_result.get_text(),
            "inventory_present":self.inventory_cache is not None,
            "inventory_entry_count":len(self.inventory_cache.get("entries",[])) if self.inventory_cache else 0,
            "last_analysis":self.system_info_model[self.system_info_rows["analysis"]][1],
            "analysis_updated_this_session":self._analysis_updated_this_session,
            "analysis_update_button":self.analysis_update_button.get_label(),
            "analysis_generation":self.report.get("analysis_database",{}).get("generation",0),
            "analysis_delta":self.report.get("analysis_database",{}).get("delta",{}),
            "inventory_incremental":self.inventory_cache.get("incremental",{}) if self.inventory_cache else {},
            "options":{key:widget.get_active() for key,widget in self.options.items()},
            "table_columns":[self.metrics_view.get_column(i).get_title()
                             for i in range(self.metrics_view.get_n_columns())],
            "table_rows":rows,
            "toggle_smoke":toggle_smoke,
            "status":self.status.get_text(),
            "progress_fraction":self.progress.get_fraction(),
            "progress_text":self.progress_text.get_text(),
            "headerbar_height":header_height,
            "screenshot":screenshot,
        }
        print("UI_SMOKE_JSON="+json.dumps(report,ensure_ascii=False),flush=True)
        self.destroy()
        return False

    def options_changed(self, *_):
        if self.busy or self.inventory_cache is None:
            return
        # Pure in-memory filtering: never start a worker, recurse the filesystem
        # or launch a compression process on checkbox changes.
        options = {key: widget.get_active() for key, widget in self.options.items()}
        self.plan = engine.summarize_migration_inventory(self.inventory_cache, options, include_root_details=False)
        self._update_migration_table(self.plan)
        self.backup_button.set_sensitive(bool(self.destination))

    def selected_compression_profile(self):
        return self.compression_combo.get_active_id() or "standard"

    def compression_changed(self, *_):
        self.compression_profile = self.selected_compression_profile()
        self._save_preferences()

    def choose_destination(self, *_):
        if self.busy:
            return
        dialog = Gtk.FileChooserNative.new(
            "Destination of the package", self, Gtk.FileChooserAction.SELECT_FOLDER,
            "Select", "Cancel"
        )
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            self.destination = dialog.get_filename()
            self.dest_entry.set_text(self.destination)
            self.dest_entry.set_tooltip_text(self.destination)
            self._save_preferences()
            self._refresh_destination_space(force=True)
            self.backup_button.set_sensitive(
                self.inventory_cache is not None and bool(self.destination)
            )
            self.log("Destination selected: " + self.destination)
        dialog.destroy()

    def start_backup(self, *_):
        if self.busy:
            return
        if self.inventory_cache is None:
            self.message("Analysis in progress", "Wait for the end of the initial analysis.")
            return
        if not self.destination:
            self.message(
                "Destination needed",
                "Choose a folder on a USB stick or an external disk.",
            )
            return
        self._open_applications_accepted = set()
        if not self._open_applications_allow_creation():
            return

        if not self._analysis_updated_this_session:
            dialog = Gtk.MessageDialog(
                transient_for=self, flags=0,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.NONE,
                text="The analysis has not been updated since the program was opened.",
            )
            dialog.format_secondary_text(
                "The local database dates from the last recorded analysis. Do you want to detect the "
                "additions, changes and deletions before creating the package?"
            )
            dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dialog.add_button("Create with the current database", Gtk.ResponseType.NO)
            dialog.add_button("Update, then create", Gtk.ResponseType.YES)
            response = dialog.run()
            dialog.destroy()
            if response == Gtk.ResponseType.CANCEL:
                return
            if response == Gtk.ResponseType.YES:
                self.update_analysis(create_after=True)
                return

        self._begin_backup()

    def _continue_backup_after_update(self):
        """Called only after the new inventory has been durably committed."""
        self._begin_backup()

    def _begin_backup(self):
        if self.busy or self.inventory_cache is None:
            return
        if not self.destination:
            self.message(
                "Destination needed",
                "Choose a folder on a USB stick or an external disk.",
            )
            return

        self._refresh_destination_space(force=True)
        free = self._destination_free_bytes
        required = int((self.plan or {}).get("required_free_bytes", 0) or 0)
        filesystem = self._destination_filesystem or "unknown"
        if filesystem in engine.FAT32_FILESYSTEMS:
            self.message(
                "Destination incompatible",
                "The FAT32 file system does not allow this package to be created.",
                True,
            )
            return
        if free is None:
            self.message(
                "Free space unknown",
                "The free space of the destination cannot be checked. "
                "The package was not created.",
                True,
            )
            return
        if required and free < required:
            self.message(
                "Not enough space",
                f"Free space: {engine.human_bytes(free)}.\n"
                f"Careful need: {engine.human_bytes(required)}.\n"
                "Free some space or choose another destination.",
                True,
            )
            return
        # Again here: the analysis may have been updated in between, and an application opened.
        if not self._open_applications_allow_creation():
            return
        if not self.confirm_plain_copy():
            return

        destination = str(self.destination)
        opts = {key: widget.get_active() for key, widget in self.options.items()}
        opts["compression_profile"] = self.selected_compression_profile()
        self._set_busy(True, "Preparing the unencrypted package…")
        self.backup_result.set_text("Creation in progress. Do not remove the external disk.")
        self.log("Starting the creation of the unencrypted package.")

        def callback(message, fraction):
            GLib.idle_add(self._progress_update, message, fraction)

        control = self.backup_control = engine.BackupControl()
        self.cancel_backup_button.set_sensitive(True)
        self.cancel_backup_button.show()

        def worker():
            try:
                result = engine.create_backup(
                    destination, opts, callback,
                    precomputed_report=self.report,
                    migration_inventory=self.inventory_cache,
                    control=control,
                )
                GLib.idle_add(self._backup_done, result, None)
            except engine.BackupCancelled as exc:
                GLib.idle_add(self._backup_done, None, str(exc), True)
            except Exception as exc:
                GLib.idle_add(self._backup_done, None, str(exc))
        threading.Thread(target=worker, daemon=True).start()

    def cancel_backup(self, *_):
        """The archive cannot be resumed, so ask once."""
        if self.backup_control and self._ask(
                "Cancel the creation of the package?",
                "The incomplete file is deleted from the destination and the stopped Docker containers are started again.",
                "Cancel the creation", "Continue", True):
            self._cancel_backup_now()

    def _cancel_backup_now(self):
        if self.backup_control:
            self.cancel_backup_button.set_sensitive(False)
            self.backup_result.set_text("Cancelling…")
            self.log("Cancellation of the creation requested.")
            # Stopping the processes can take a moment: not in the GTK thread.
            threading.Thread(target=self.backup_control.cancel, daemon=True).start()

    def _not_included_items(self):
        return engine.not_included(
            self.inventory_cache, {key: box.get_active() for key, box in self.options.items()})

    def _not_included_text(self):
        return engine.not_included_headline(engine.not_included_totals(self._not_included_items()))

    def _show_not_included_headline(self):
        items = self._not_included_items()
        totals = engine.not_included_totals(items)
        main = engine.not_included_headline({"count": totals["count"], "bytes": totals["bytes"]}) + "…"
        markup = GLib.markup_escape_text(main)
        if totals["on_purpose_count"]:
            size = totals["on_purpose_bytes"]
            extra = (f"+ {engine.human_bytes(size)} left on purpose" if size else "+ items left on purpose")
            kinds = [name for prefix, name in (("Ollama models", "Ollama models"), ("Timeshift snapshots", "Timeshift"))
                     if any(item.get("on_purpose") and item["reason"].startswith(prefix) for item in items)]
            if kinds:
                extra += " (" + ", ".join(kinds) + ")"
            markup += "\n<small>" + GLib.markup_escape_text(extra) + "</small>"
        self.not_included_headline = engine.not_included_headline(totals)
        self.not_included_label.set_markup(markup)
        self.not_included_button.set_tooltip_text(
            self.not_included_headline + ". What the package would not contain with the ticked boxes: "
            "path, size and reason. The Ollama models are downloaded again and the Timeshift snapshots only "
            "serve this computer: they are left on purpose.")

    def _refresh_not_included(self):
        """Count what is left out once the window is idle, not at each click."""
        def refresh():
            self._not_included_pending = False
            if self.inventory_cache is not None:
                self._show_not_included_headline()
                self.not_included_button.set_sensitive(True)
            return False

        if not self._not_included_pending:
            self._not_included_pending = True
            GLib.idle_add(refresh, priority=GLib.PRIORITY_LOW)

    def show_not_included(self, *_):
        """What the package would not contain, with the reason, before creating it."""
        if self.inventory_cache is None:
            return
        items = self._not_included_items()
        dialog = Gtk.Dialog(title="Not included in the package", transient_for=self, modal=True)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(960, 520)
        area = dialog.get_content_area()
        area.set_spacing(8)
        area.set_border_width(10)
        regular, purpose = engine.split_on_purpose(items)
        shown, small = engine.split_small_not_included(regular)
        hint = ("All the rest of the home folder is taken. The same list is written in the package "
                "(RESTORE-INFO/NOT-INCLUDED.md).")
        if purpose:
            hint += (" “Left on purpose” is not missing: the Ollama models are downloaded again on the new "
                     "computer, the Timeshift snapshots only restore this one.")
        if small:
            hint += (" The items of less than 1 MB are grouped by reason: click on the triangle of a “small "
                     "items” line (or double-click the line) to see them.")
        area.pack_start(self._info(hint), False, False, 0)
        model = Gtk.TreeStore(str, str, str)
        home = str(Path.home())

        def shown_path(path):
            path = plain(path)
            return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path

        for item in shown:
            size = engine.human_bytes(item["bytes"]) if item.get("bytes") else "—"
            model.append(None, [shown_path(item["path"]), size, plain(item["reason"])])
        for group in small:
            parent = model.append(None, [engine.small_items_label(group["count"]) + " (less than 1 MB each)",
                                         engine.human_bytes(group["bytes"]), plain(group["reason"])])
            for item in group["items"]:
                model.append(parent, [shown_path(item["path"]), engine.human_bytes(item["bytes"]), ""])
        purpose_row = None
        if purpose:
            purpose_size = sum(item.get("bytes") or 0 for item in purpose)
            purpose_row = model.append(None, [f"Left on purpose ({len(purpose)})",
                                              engine.human_bytes(purpose_size) if purpose_size else "—",
                                              "Not missing on the new computer"])
            for item in purpose:
                size = engine.human_bytes(item["bytes"]) if item.get("bytes") else "—"
                model.append(purpose_row, [shown_path(item["path"]), size, plain(item["reason"])])
        view = Gtk.TreeView(model=model)
        view.connect("row-activated", lambda tree, path, _column: (
            tree.collapse_row(path) if tree.row_expanded(path) else tree.expand_row(path, False)))
        self.not_included_view = view
        view.set_grid_lines(Gtk.TreeViewGridLines.HORIZONTAL)
        view.set_tooltip_column(0)
        view.get_style_context().add_class("overview-table")
        for title, column, width, align in (("Item", 0, 330, 0.0), ("Size", 1, 100, 1.0), ("Reason", 2, 420, 0.0)):
            renderer = Gtk.CellRendererText()
            renderer.set_property("xalign", align)
            renderer.set_property("xpad", 7)
            if column == 0:
                renderer.set_property("ellipsize", Pango.EllipsizeMode.MIDDLE)
            if column == 2:
                renderer.set_property("wrap-width", 480)
                renderer.set_property("wrap-mode", Pango.WrapMode.WORD_CHAR)
            view_column = Gtk.TreeViewColumn(title, renderer, text=column)
            view_column.set_min_width(width)
            view_column.set_resizable(True)
            view_column.set_expand(column == 0)
            view.append_column(view_column)
        if purpose_row is not None:
            view.expand_row(model.get_path(purpose_row), False)
        area.pack_start(self._scroller(view), True, True, 0)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    OPEN_RETRY, OPEN_ANYWAY = 1, 2

    def _open_applications_allow_creation(self):
        """Browsers and mail clients open on a profile about to be copied: close them, or go on knowingly."""
        options = {key: box.get_active() for key, box in self.options.items()}
        while True:
            found = [label for label in open_applications.running(Path.home(), self.inventory_cache, options)
                     if label not in self._open_applications_accepted]
            if not found:
                return True
            names = ", ".join(found)
            one = len(found) == 1
            dialog = Gtk.MessageDialog(
                transient_for=self, flags=0, message_type=Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.NONE, text=f"Close first: {names}")
            dialog.format_secondary_text(
                ("This application is open. It keeps changing its" if one
                 else "These applications are open. They keep changing their")
                + " databases: passwords, cookies, sessions, history, messages. "
                "Copied while it changes, a database may arrive damaged on the new computer, and the "
                "application then sets it aside: signed out of the web sites, passwords or messages lost.\n\n"
                + ("Close it" if one else "Close them") + " completely (Quit menu), then “Try again”.\n\n"
                "“Create anyway”: these databases may be copied in an unusable state. "
                "The files changed during the copy will be named at the end.")
            dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dialog.add_button("Create anyway", self.OPEN_ANYWAY)
            dialog.add_button("Try again", self.OPEN_RETRY)
            dialog.set_default_response(Gtk.ResponseType.CANCEL)
            response = dialog.run()
            dialog.destroy()
            if response == self.OPEN_RETRY:
                continue
            if response == self.OPEN_ANYWAY:
                self._open_applications_accepted.update(found)
                self.log(f"Creation requested while {names} " + ("is open." if one else "are open."))
                return True
            return False

    def confirm_plain_copy(self):
        dialog = Gtk.MessageDialog(
            transient_for=self, flags=0, message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.CANCEL, text="Create a copy without encryption?"
        )
        dialog.format_secondary_text(
            "The package will contain in plain form everything that is ticked: documents, keys, passwords and "
            "sessions saved by the applications, Wi-Fi and network access. Anyone who holds the medium will be "
            "able to read them: keep it in a safe place.\n\n"
            + self._not_included_text() + "."
            + ("\n\n" + plain(self._inventory_failures_text()) if self._inventory_failures_text() else "")
        )
        dialog.add_button("See the “Not included” list", Gtk.ResponseType.HELP)
        dialog.add_button("Create the unencrypted package", Gtk.ResponseType.OK)
        response = dialog.run()
        while response == Gtk.ResponseType.HELP:
            self.show_not_included()
            response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def _backup_done(self, result, error, cancelled=False):
        stuck = list(self.backup_control.containers_to_restart) if self.backup_control else []
        self.backup_control = None
        self.cancel_backup_button.hide()
        self._set_busy(False)
        self._refresh_destination_space(force=True)
        if cancelled and stuck:
            # Said even when the window is about to close: a service of this computer is down.
            self.backup_result.set_text(plain(error))
            self.log(error)
            self.message("Creation cancelled, Docker container to be started again", error, True)
        if self._finish_close():
            return False
        if cancelled:
            self.backup_result.set_text(plain(error))
            if not stuck:
                self.log(error)
            return False
        if error:
            self.backup_result.set_text(plain("Failed: " + error))
            self.log("The package failed: " + error)
            self.message("Creation impossible", error, True)
            return False
        changes = result.get("profile_changes") or []
        integrity = ("integrity of the archive checked, except for these files copied while they were changing:\n"
                     + "\n".join(open_applications.describe(changes))
                     + "\nClose " + ", ".join(change["application"] for change in changes)
                     + " on this computer, then create the package again: these files may be unusable."
                     if changes else "integrity checked.")
        text = (
            f"Archive created: {result['archive_size_human']} · "
            f"{grouped(result['source_files'])} source files · compression {result['compression_label']} · "
            f"real duration {result['actual_archive_duration']} · {integrity}\n"
            f"{result['archive']}\nSHA-256: {result['sha256']}\n"
            f"Docker: {result['docker']['images_saved']} images saved, "
            f"{result['docker']['volumes_exported']} volumes exported. "
            f"System settings files: {result.get('system_files_copied', 0)}."
        )
        remarks = [f"{count} {engine.WARNING_KINDS[kind]}"
                   for kind, count in result.get("warnings_by_kind", {}).items()]
        text += ("\nRemarks on the copy: " + "; ".join(remarks) + ". Details in COPY_WARNINGS.json."
                 if remarks else "\nNo remark on the copy.")
        totals = result.get("not_included_totals") or {
            "count": result.get("not_included", 0), "bytes": result.get("not_included_bytes", 0)}
        text += "\n" + engine.not_included_headline(totals) + ". List in NOT-INCLUDED.md."
        incomplete = self._inventory_failures_text()
        if incomplete:
            text += "\n" + incomplete
        containers = result.get("containers_to_restart") or []
        if containers:
            text = engine.containers_down_text(containers) + "\n\n" + text
        essential = result.get("essential_failures") or []
        if essential:
            count = len(essential)
            names = [f"• {item['what']}: {item['error']} ({item['path']})" for item in essential]
            text = (("One chosen item is missing or damaged" if count == 1 else
                     f"{count} chosen items are missing or damaged") + " in this package:\n"
                    + "\n".join(names[:12]) + (f"\n• and {count - 12} more" if count > 12 else "")
                    + "\nKeep this computer as it is, correct the cause, then create the package again. Complete list "
                    "in NOT-INCLUDED.md.\n\n" + text)
            self.backup_result.set_text(plain(
                f"INCOMPLETE package: {grouped(count)} chosen item(s) missing or damaged, among them "
                f"{essential[0]['what']}. See the activity log.\n{result['archive']}"))
            self.log(text)
            self.message("Package created, but incomplete", text, True)
            return False
        if changes:
            applications = ", ".join(change["application"] for change in changes)
            self.backup_result.set_text(
                f"Package created: {result['archive_size_human']}. {result['archive']}\n"
                f"To be done again: {applications} changed files during the copy. "
                + ("Close it" if len(changes) == 1 else "Close them")
                + ", then create the package again.")
            self.log(text)
            self.message("Package created, to be done again for " + applications, text, True)
            return False
        if containers:
            self.backup_result.set_text(plain(
                f"Package created and checked: {result['archive_size_human']}. {result['archive']}\n"
                "To be started again on this computer: docker start " + " ".join(item["name"] for item in containers)))
            self.log(text)
            self.message("Package created, Docker container to be started again", text, True)
            return False
        self.backup_result.set_text(
            f"Package created and checked: {result['archive_size_human']}. {result['archive']}\n"
            + (f"Remarks on the copy: {sum(result['warnings_by_kind'].values())}, see the activity log."
               if remarks else "No remark on the copy."))
        self.log(text)
        self.message("Package created", text)
        return False

    def update_from_github(self, *_):
        if self.busy:
            return
        self._set_busy(True, "Checking GitHub…")
        self.log("Looking for a new version on GitHub.")
        def worker():
            try:
                outcome = app_update.check_and_update(ROOT, APP_VERSION)
            except Exception as exc:  # never leave the window busy
                outcome = {"kind": app_update.IMPOSSIBLE, "title": app_update.TITLES[app_update.IMPOSSIBLE],
                           "body": f"Unexpected error: {exc}. Nothing was changed.",
                           "before": None, "after": None}
            GLib.idle_add(self._update_done, outcome)
        threading.Thread(target=worker, daemon=True).start()

    def _update_done(self, outcome):
        self._set_busy(False)
        self.log(outcome["title"] + " — " + outcome["body"])
        if outcome["kind"] == app_update.INSTALLED or (
                outcome["kind"] == app_update.UP_TO_DATE and outcome["after"]
                and outcome["after"] != APP_VERSION):
            self.restart_label.set_text(
                f"Version {outcome['after'] or 'new'} installed: the version {APP_VERSION} keeps "
                "running until the application is restarted.")
            self.restart_label.show()
            self.restart_button.show()
            self.restart_bar.show()
        self.show_update_result(outcome)
        return False

    def show_update_result(self, outcome):
        """One dialog per outcome; only an installed update offers to restart."""
        if outcome["kind"] != app_update.INSTALLED:
            self.message(outcome["title"], outcome["body"], outcome["kind"] == app_update.IMPOSSIBLE)
            return
        if self._ask(outcome["title"], outcome["body"], "Restart now", "Later", info=True):
            self.restart_application()

    def _task_running(self):
        if self.backup_control:
            return "a package is being created"
        if self.cleanup_running:
            return "a cleanup is in progress"
        if self.busy:
            return "an operation is in progress"
        return ""

    def restart_application(self):
        """Start the same interpreter on the same script again; refused while a task runs."""
        task = self._task_running()
        if task:
            self.message("Restart impossible for the moment",
                         f"The restart is waiting: {task}. Use the “Restart now” button at the top of the "
                         "window when it is finished.", True)
            return False
        self._save_geometry()
        self.log("Restarting the application.")
        engine.stop_background_measures()
        os.execv(sys.executable, [sys.executable, str(SCRIPT), *sys.argv[1:]])
        return True


def other_window_shown():
    """Bring forward the window that already runs for this account. False when it cannot be reached."""
    caller = Gio.Application(application_id=APPLICATION_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
    try:
        caller.register(None)
        if not caller.get_is_remote():
            return False
        caller.activate()
        caller.get_dbus_connection().flush_sync(None)
        return True
    except GLib.Error:
        return False


def answer_other_starts(window):
    """Show this window when the program is started again; the window keeps the result."""
    # REPLACE: after a restart, the name of the previous run may linger for an instant.
    listener = Gio.Application(application_id=APPLICATION_ID, flags=Gio.ApplicationFlags.ALLOW_REPLACEMENT
                               | Gio.ApplicationFlags.REPLACE)

    def show(*_arguments):
        window.log("The program is already open: its window is brought to the front.")
        window.present()

    listener.connect("activate", show)
    try:
        listener.register(None)
    except GLib.Error:
        return None  # no session bus: the lock alone still keeps a single window
    return listener


def already_open():
    """Tell the user where the program is; there is never a second window."""
    if other_window_shown():
        Gdk.notify_startup_complete()
        return
    dialog = Gtk.MessageDialog(
        message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK,
        text="Mint Migration Manager is already open")
    dialog.format_secondary_text(
        "A window of this account is open, or finishes an operation before it closes. Two windows would "
        "share the same analysis and the same containers: use that one.")
    dialog.run()
    dialog.destroy()


def continue_without_apt():
    """Explain what is missing on a system without APT; True when the user goes on all the same."""
    dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.WARNING, buttons=Gtk.ButtonsType.NONE,
                               text="This system does not use APT")
    dialog.format_secondary_text(
        "Mint Migration Manager is made for Linux Mint, Ubuntu, Debian and the distributions built on them. Here, "
        "the home folder and the settings can be copied, but the list of the software of the distribution will be "
        "empty, and the restore guide speaks of APT.")
    dialog.add_button("Quit", Gtk.ResponseType.CANCEL)
    dialog.add_button("Continue all the same", Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.CANCEL)
    answer = dialog.run()
    dialog.destroy()
    return answer == Gtk.ResponseType.OK


def main():
    if "--self-test" in sys.argv:
        r=engine.scan_system()
        inventory=engine.build_migration_inventory(r)
        p=engine.summarize_migration_inventory(
            inventory,{key:True for key in engine.MIGRATION_OPTION_ORDER}
        )
        print(json.dumps({"summary":r["summary"],"selection":{
            "files":p["files"],"bytes":p["bytes"],"size":p["human_size"],
            "rows":p["rows"]}},ensure_ascii=False,indent=2))
        return
    try:
        lock=single_instance.acquire(INSTANCE_LOCK)
    except OSError as exc:
        # A place without locks must not prevent the program from starting.
        lock=exc
    if lock is None:
        already_open()
        return
    if not engine.apt_available() and not continue_without_apt():
        return
    win=MainWindow()
    if isinstance(lock,OSError):
        win.log(f"A second window could not be detected on this computer: {lock}")
    win.instance_listener=answer_other_starts(win)
    win.show_all()
    GLib.idle_add(win.notebook.set_current_page, 0)
    if "--test-update" in sys.argv:
        def report_update(outcome):
            print(("ERROR: " if outcome["kind"] == app_update.IMPOSSIBLE else "RESULT: ")
                  + outcome["title"] + " — " + outcome["body"], flush=True)
            win.destroy()
        win.show_update_result = report_update
        GLib.idle_add(win.update_button.clicked)
    if "--test-analysis-update" in sys.argv:
        GLib.idle_add(win.analysis_update_button.clicked)
    Gtk.main()

if __name__=="__main__":
    main()
