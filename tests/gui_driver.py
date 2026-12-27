"""Drives the real window for test_gui_behaviour.py, on a virtual screen and a synthetic HOME.

The engines are replaced: nothing is analysed, copied or deleted.
"""
import json
import os
import socket
import sys
import time
from pathlib import Path

assert os.environ.get("MMM_GUI_TEST_HOME") == os.environ["HOME"] == str(Path.home())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mint_migration_manager as app
from gi.repository import Gtk

facts, popups, questions, answers = {}, [], [], []


def pump(condition, timeout=20):
    limit = time.time() + timeout
    while time.time() < limit:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        if condition():
            return True
        time.sleep(0.01)
    return False


def answer(dialog):
    buttons = [dialog.get_widget_for_response(response)
               for response in (Gtk.ResponseType.CANCEL, Gtk.ResponseType.OK, 1, 2)]
    questions.append([dialog.get_property("text"), dialog.get_property("secondary-text"),
                      [button.get_label() for button in buttons if button]])
    response = answers.pop(0)
    return response() if callable(response) else response


Gtk.MessageDialog.run = answer
app.MainWindow.message = lambda self, title, body, error=False: popups.append([title, body, error])
app.MainWindow.load_saved_analysis = lambda self: None

# A system without APT: the question comes before the window, and “Quit” is the default.
answers += [Gtk.ResponseType.CANCEL, Gtk.ResponseType.OK]
facts["without_apt"] = [app.continue_without_apt(), app.continue_without_apt(), questions[:1]]
questions.clear()

runs = []


def item(identity, size, blocked="", ticked=True, admin=False):
    return {"id": identity, "label": app.cleanup.LABELS[identity], "bytes": size, "detail": "detail", "text": "",
            "blocked": blocked, "ticked": ticked and not blocked, "admin": admin, "overlap": 0, "paths": []}


ANALYSIS = {"items": [item("bleachbit-user", 10 * 1024 ** 2), item("bleachbit-admin", None, admin=True),
                      item("mesa", 1024 ** 2), item("vscode-caches", 5, "VS Code is open"),
                      item("flatpak-data", 7, ticked=False),
                      {**item("kernels", 2 * 1024 ** 3, ticked=False, admin=True),
                       "summary": "43 packages of 15 old kernels (6.14, 6.17, 7.0); kept: 7.0.0-44, "
                                  "running and the most recent"}],
            "running": ["Firefox"], "choices": ["trash emptied"]}


def fake_run(progress=None, home=None, selection=None, analysis=None):
    runs.append(selection)
    return {"rows": [{"id": "bleachbit-user", "label": "", "status": "done", "bytes": 1024 ** 2, "detail": "ok"},
                     {"id": "bleachbit-admin", "label": "", "status": "cancelled", "bytes": 0,
                      "detail": "Administrator authorisation cancelled."}],
            "total_bytes": 1024 ** 2, "title": "Cleanup incomplete: administrator authorisation cancelled",
            "complete": False, "running": ["Firefox"], "errors": [], "privileged_authentications": 1}


app.cleanup.analyse = lambda progress=None, home=None: ANALYSIS
app.cleanup.run_cleanup = fake_run
CANCEL, OK = Gtk.ResponseType.CANCEL, Gtk.ResponseType.OK


def widgets_under(window, widget):
    """Mapped widgets whose area meets widget's, the window's internal children (tab row, header
    bar) included; the widget's own ancestors and descendants (a button's label) do not count."""
    if not widget.get_visible():
        return []
    left, top = widget.translate_coordinates(window, 0, 0)
    size = widget.get_allocation()
    found, stack = [], [window]
    while stack:
        current = stack.pop()
        if isinstance(current, Gtk.Container):
            current.forall(stack.append)
        if current is widget or widget.is_ancestor(current) or current.is_ancestor(widget) \
                or not current.get_mapped():
            continue
        place = current.translate_coordinates(window, 0, 0)
        if not place:
            continue
        other = current.get_allocation()
        if place[0] < left + size.width and left < place[0] + other.width and \
                place[1] < top + size.height and top < place[1] + other.height:
            found.append(type(current).__name__)
    return found


def table(window):
    return {row[app.IDENTITY]: [row[app.TICKED], row[app.SIZE], row[app.STATE]] for row in window.cleanup_model}


window = app.MainWindow()
window.show_all()
pump(lambda: False, 0.3)
facts["minimum_height"] = window.get_preferred_size()[0].height
facts["minimum_width"] = window.get_preferred_size()[0].width
# A 1024×600 screen with a 40-pixel panel leaves 560 pixels; the window there.
window.resize(1014, 504)
pump(lambda: False, 0.6)
scroll = window.backup_scroller.get_vadjustment()
facts["small_screen"] = {
    "height": window.get_allocation().height,
    "status_bottom": window.status.get_parent().translate_coordinates(window, 0, 0)[1]
    + window.status.get_parent().get_allocation().height,
    "scroll_bar_always_drawn": not window.backup_scroller.get_overlay_scrolling(),
    "pages_always_drawn": [not page.get_overlay_scrolling() for page in
                           (window.notebook.get_nth_page(index) for index in (2, 3, 4))],
    "hidden_below": scroll.get_upper() - scroll.get_page_size(),
    "hint_shown": window.backup_scroll_hint.get_visible(),
    # The hint lies over no field, path or button.
    "hint_covers": widgets_under(window, window.backup_scroll_hint),
}
window.notebook.set_current_page(1)
pump(lambda: False, 0.3)
facts["small_screen"]["hint_on_cleanup_tab"] = window.backup_scroll_hint.get_visible()
window.notebook.set_current_page(0)
pump(lambda: False, 0.3)
facts["small_screen"]["hint_back_on_create_tab"] = window.backup_scroll_hint.get_visible()
scroll.set_value(scroll.get_upper())
pump(lambda: False, 0.3)
facts["small_screen"]["hint_after_scrolling"] = window.backup_scroll_hint.get_visible()
scroll.set_value(0)
pump(lambda: False, 0.3)
facts["small_screen"]["hint_after_scrolling_back_up"] = window.backup_scroll_hint.get_visible()
# The hint is a button; a click brings “Data to transfer” into view.
window.backup_scroll_hint_dismissed = False
window._update_backup_scroll_hint()
pump(lambda: window.backup_scroll_hint.get_visible(), 2)
facts["small_screen"]["hint_is_button"] = isinstance(window.backup_scroll_hint, app.Gtk.Button)
facts["small_screen"]["hint_shown_again"] = window.backup_scroll_hint.get_visible()
window.backup_scroll_hint.clicked()
pump(lambda: False, 0.3)
frame_top = window.backup_data_frame.translate_coordinates(window.backup_scroller.get_child().get_child(), 0, 0)[1]
facts["small_screen"]["hint_click"] = {
    "scrolled": scroll.get_value() > 0,
    "frame_in_view": scroll.get_value() <= frame_top < scroll.get_value() + scroll.get_page_size(),
    "hint_after": window.backup_scroll_hint.get_visible(),
}
window.resize(1180, 700)
pump(lambda: False, 0.6)
facts["clean_enabled_before_analysis"] = window.cleanup_button.get_sensitive()

window.cleanup_analyse_button.clicked()
pump(lambda: not window.busy)
facts["runs_after_analysis"] = len(runs)
facts["analysed"] = table(window)
facts["analysis_summary"] = window.cleanup_summary.get_text()
answers.append(CANCEL)
window._confirm_cleanup(["kernels"])
facts["kernel_confirmation"] = questions[-1][1]
window._cleanup_toggled(None, 2)
window._cleanup_toggled(None, 3)  # line not available: the box does not change
facts["total"] = window.cleanup_total_label.get_text()
answers.append(CANCEL)
window.cleanup_button.clicked()
pump(lambda: False, 0.1)
facts["runs_after_refusal"] = len(runs)
answers.append(OK)
window.cleanup_button.clicked()
pump(lambda: bool(runs) and not window.busy)
facts["runs"] = runs
facts["confirmation"] = questions[-1]
facts["cleaned"] = table(window)
facts["cleanup_popup"] = popups.pop()
facts["clean_enabled_after"] = window.cleanup_button.get_sensitive()

result = {"archive_size_human": "1 GB", "source_files": 3, "compression_label": "x", "actual_archive_duration": "1 s",
          "archive": "/dest/a", "sha256": "0", "docker": {"images_saved": 0, "volumes_exported": 0},
          "warnings_by_kind": {"link": 2}, "not_included": 4, "not_included_bytes": 10, "system_files_copied": 5}
window._backup_done(result, None)
facts["backup_popup"] = popups.pop()

# Update button: each outcome, then the restart rules.
outcomes, restarts = [], []
app.app_update.check_and_update = lambda root, running: outcomes.pop(0)
app.os.execv = lambda program, arguments: restarts.append(arguments)


RUNNING = app.APP_VERSION  # the fixtures follow the version that runs, not a fixed number


def outcome(kind, body, after=RUNNING):
    return {"kind": kind, "title": app.app_update.TITLES[kind], "body": body, "before": RUNNING, "after": after}


def press_update():
    window.update_button.clicked()
    pump(lambda: not window.busy and not outcomes)
    pump(lambda: False, 0.1)


def log_text():
    buffer = window.log_buffer
    return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)


outcomes.append(outcome("up_to_date", f"Version {RUNNING}, checked on 2026-12-21 at 10:05: it is the latest one."))
press_update()
facts["update_up_to_date"] = popups.pop()
facts["banner_after_up_to_date"] = window.restart_bar.get_visible()
outcomes.append(outcome("impossible", "No network connection. Nothing was changed."))
press_update()
facts["update_impossible"] = popups.pop()
outcomes.append(outcome("installed", f"Version {RUNNING} → 9.9.9: 2 changes installed.", "9.9.9"))
answers.append(CANCEL)
press_update()
facts["update_installed"] = questions[-1]
facts["banner"] = [window.restart_bar.get_visible(), window.restart_label.get_text()]
facts["update_log"] = log_text()
facts["restarts_after_later"] = len(restarts)
window._set_busy(True, "Analyse")
window.restart_button.clicked()
facts["restart_while_busy"] = [popups.pop()[0], len(restarts)]
window._set_busy(False)
window.restart_button.clicked()
facts["restart"] = restarts[-1] if restarts else None
facts["script"] = [app.sys.executable, str(app.SCRIPT)]

closed = []
window.connect("destroy", lambda *_: closed.append(1))
window._set_busy(True, "Analyse")
answers.append(CANCEL)
window.close()
pump(lambda: not answers, 5)
pump(lambda: False, 0.2)
facts["open_after_refused_close"] = not closed
window._set_busy(False)

# A creation that lasts until it is cancelled.
controls = []


def fake_backup(destination, options, callback, control=None, **_options):
    controls.append(control)
    while not control.cancelled:
        time.sleep(0.01)
    control.check()


app.engine.create_backup = fake_backup
destination = Path.home().parent / "destination"
destination.mkdir()
window.inventory_cache, window.report, window.destination = {"entries": []}, {}, str(destination)


def create():
    answers.append(OK)
    window._begin_backup()
    return pump(lambda: bool(controls))


create()
facts["cancel_button_visible"] = window.cancel_backup_button.get_visible()
answers.append(CANCEL)
window.cancel_backup_button.clicked()
facts["cancelled_after_refusal"] = controls[-1].cancelled
answers.append(OK)
window.cancel_backup_button.clicked()
facts["stopped"] = pump(lambda: not window.busy)
facts["cancel_text"] = window.backup_result.get_text()
facts["popups_after_cancel"] = len(popups)

# A browser open on a profile about to be copied: a process named chrome that holds the profile's lock,
# as Chrome does (SingletonLock, a link to "host-pid").
chrome = Path.home() / ".config/google-chrome/Default"
chrome.mkdir(parents=True)
(chrome.parent / "SingletonLock").symlink_to(f"{socket.gethostname()}-4242")
window.inventory_cache = {"entries": [(str(chrome / "Cookies"), 1, 10, ["personal_data"])]}
browser = [app.open_applications.cleanup_targets.Process(4242, os.getuid(), frozenset({"chrome"}), ("/tmp/chrome",))]
app.open_applications.cleanup_targets.running_processes = lambda details=False: list(browser)
asked, started = len(questions), len(controls)
answers.append(CANCEL)
window._analysis_updated_this_session = False
window.start_backup()                       # asked first, before the analysis question
pump(lambda: False, 0.2)
facts["open_question"] = questions[asked]
facts["open_cancel_started"] = len(controls) - started
facts["open_questions_on_cancel"] = len(questions) - asked


def close_browser():
    browser.clear()                          # its lock stays behind, as after a crash: a dead pid is not open
    return window.OPEN_RETRY


window._analysis_updated_this_session = True
asked = len(questions)
answers.append(close_browser)                # “Try again” after closing it; create() confirms the copy
create()
facts["open_retry"] = [question[0] for question in questions[asked:]]
answers.append(OK)
window.cancel_backup_button.clicked()
pump(lambda: not window.busy)
popups.clear()

browser.extend([app.open_applications.cleanup_targets.Process(4242, os.getuid(), frozenset({"chrome"}), ()),
                app.open_applications.cleanup_targets.Process(4243, os.getuid(), frozenset({"thunderbird"}), ())])
(Path.home() / ".thunderbird/x.default").mkdir(parents=True)
(Path.home() / ".thunderbird/x.default/lock").symlink_to("127.0.1.1:+4243")
window.inventory_cache["entries"].append((str(Path.home() / ".thunderbird/x.default/abook.sqlite"), 2, 5,
                                          ["personal_data"]))
changed = {**result, "warnings_by_kind": {"changed": 2},
           "profile_changes": [{"application": "Google Chrome", "files": ["Default/Cookies", "Default/Login Data"],
                                "count": 2}]}
app.engine.create_backup = lambda *arguments, **options: changed
asked = len(questions)
answers.extend([window.OPEN_ANYWAY, OK])
window._begin_backup()
pump(lambda: not window.busy and bool(popups))
facts["open_anyway_question"] = questions[asked]
facts["changed_popup"] = popups.pop()
facts["changed_line"] = window.backup_result.get_text()
facts["changed_log"] = log_text()

# “Not included” lists items of 1 MB or more one per line, the small ones by reason.
CACHE_REASON, PYC_REASON = "cache of an application, made again automatically", "compiled Python files"
saved_cache = dict(window.inventory_cache)
window.inventory_cache["left_out"] = (
    [{"path": str(Path.home() / ".cache/big"), "reason": CACHE_REASON, "bytes": 3 * 1024 ** 2,
      "groups": [], "taken_by": []},
     {"path": "/timeshift", "reason": "Timeshift snapshots", "bytes": None, "groups": [], "taken_by": []}]
    + [{"path": str(Path.home() / f".cache/small{index}"), "reason": CACHE_REASON, "bytes": 10240,
        "groups": [], "taken_by": []} for index in range(3)]
    + [{"path": str(Path.home() / "p/__pycache__"), "reason": PYC_REASON, "bytes": 2048, "groups": [], "taken_by": []}])


def read_not_included(dialog):
    facts["not_included_rows"] = [[row[0], row[1], row[2], [[child[0], child[1]] for child in row.iterchildren()]]
                                  for row in window.not_included_view.get_model()]
    return Gtk.ResponseType.CLOSE


plain_run, Gtk.Dialog.run = Gtk.Dialog.run, read_not_included
window.show_not_included()
# A name that is not valid UTF-8 stopped the list from opening.
rows = facts["not_included_rows"]
window.inventory_cache["left_out"] = [{"path": str(Path.home() / "caf\udce9"), "reason": CACHE_REASON,
                                       "bytes": 3 * 1024 ** 2, "groups": [], "taken_by": []}]
window.show_not_included()
facts["odd_name"], facts["not_included_rows"] = facts["not_included_rows"], rows
Gtk.Dialog.run = plain_run
window.inventory_cache = saved_cache

# A package without one of the chosen data, after an analysis that lacked an answer.
window.report = {**(window.report or {}), "inventory_failures": [
    {"what": "Flatpak applications", "tool": "flatpak", "error": "no answer within 60 s"}]}
app.engine.create_backup = lambda *arguments, **options: {**result, "essential_failures": [
    {"what": "disk of the VM win11", "path": "/images/win11.qcow2", "kind": "absent", "error": "reading refused"},
    {"what": "read error of the disk", "path": "/home/x/caf\udce9", "kind": "absent", "error": "Input/output error"}],
    "essential_data_complete": False}
browser.clear()
popups.clear()
answers.append(OK)
window._begin_backup()
pump(lambda: not window.busy and bool(popups))
facts["incomplete_confirmation"] = questions[-1][1]
facts["incomplete_popup"] = popups.pop()
facts["incomplete_line"] = window.backup_result.get_text()
window.report.pop("inventory_failures")

# A sound package, and a container of this computer that did not come back.
DOWN = [{"name": "base", "error": "port is already allocated"}]
app.engine.create_backup = lambda *arguments, **options: {**result, "warnings_by_kind": {},
                                                          "containers_to_restart": DOWN}
answers.append(OK)
window._begin_backup()
pump(lambda: not window.busy and bool(popups))
facts["container_popup"] = [popups.pop(), window.backup_result.get_text()]


def cancelled_backup(destination, options, callback, control=None, **_options):
    control.containers_to_restart = DOWN
    raise app.engine.BackupCancelled("Creation cancelled.\n" + app.engine.containers_down_text(DOWN))


app.engine.create_backup = cancelled_backup
answers.append(OK)
window._begin_backup()
pump(lambda: not window.busy and bool(popups))
facts["container_cancelled"] = popups.pop()


# An analysis that cannot be recorded (full disk) is still an analysis.
class FullDisk:
    def save(self, report, inventory):
        raise OSError(28, "No space left on device")


plain_store, window.inventory_store = window.inventory_store, FullDisk()
app.engine.scan_system = lambda *arguments, **options: {"summary": {}, "timestamp": "2026-12-25T10:00:00+01:00"}
app.engine.build_migration_inventory = lambda *arguments, **options: {"entries": [("a", 1, 1, frozenset())]}
app.engine.summarize_migration_inventory = lambda *arguments, **options: {}
finished = []
window._scan_done = lambda report, inventory, plan, error, metadata, *rest: finished.append(
    [error, metadata["file_count"], inventory is not None]) or window._set_busy(False)
window.refresh_scan()
pump(lambda: bool(finished) and not window.busy)
facts["unsaved_analysis"] = [finished, "No space left on device" in log_text()]
window.inventory_store = plain_store
app.engine.create_backup = fake_backup
browser.clear()
controls.clear()
create()
answers.append(OK)
window.close()
facts["closed_after_cancelling"] = pump(lambda: bool(closed)) and controls[-1].cancelled
print("FACTS=" + json.dumps(facts), flush=True)
os._exit(0)
