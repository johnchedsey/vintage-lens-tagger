"""Regression tests that drive the real window, with exiftool replaced by an
in-memory fake. Skipped where Tk can't open a window."""

import gc
import time
import tkinter as tk
from pathlib import Path

import pytest

import google_sheets as gs
import lens_core as core
import lens_tagger as app_module

SUPER_TAKUMAR = {"focal_length": "28", "lens_maker": "Pentax", "lens_model": "Super-Takumar f3.5"}
HELIOS = {"focal_length": "58", "lens_maker": "KMZ", "lens_model": "Helios 44-2 f2"}


class FakeExiftool:
    """Holds {file: {field: value}} and answers the app's exiftool calls."""

    def __init__(self, tags: dict[Path, dict]):
        self.tags = tags
        self.writes = 0
        self.ignore_writes = False  # simulate exiftool "succeeding" without writing

    def read_existing_tags(self, _exe, files):
        return [dict(self.tags[f]) for f in files]

    def run_exiftool(self, _exe, args, files=(), timeout=None):
        tag_to_field = {tag: field for field, tags in core.WRITE_TARGETS.items() for tag in tags}
        if "-n" in args:  # verification read
            records = []
            for f in files:
                rec = {"SourceFile": str(f)}
                for tag, field in tag_to_field.items():
                    if self.tags[f].get(field):
                        rec[tag] = self.tags[f][field]
                records.append(rec)
            import json
            return core.ExiftoolResult(0, json.dumps(records), "")
        self.writes += 1
        if not self.ignore_writes:
            for arg in args:
                tag, sep, value = arg[1:].partition("=")
                if sep and tag in tag_to_field:
                    for f in files:
                        self.tags[f][tag_to_field[tag]] = value
        return core.ExiftoolResult(0, f"    {len(files)} image files updated", "")


class FakeSheets:
    """Stands in for google_sheets.SheetsClient."""

    def __init__(self, rows):
        self.rows = rows
        self.error = None
        self.calls = 0
        self.signed_in = True

    def pick_sheet(self, cancel):
        if self.error:
            raise self.error
        self.signed_in = True
        return SHEET_ID

    def list_tabs(self, spreadsheet_id):
        return "My Lenses", [(0, "Notes"), (777, "Lenses")]

    def sign_out(self):
        self.signed_in = False

    def fetch_rows(self, spreadsheet_id, gid):
        self.calls += 1
        if self.error:
            raise self.error
        return gs.SheetData(spreadsheet_id, 777 if gid is None else gid, "My Lenses", "Lenses",
                            [list(r) for r in self.rows])


SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
SHEET_ROWS = [["Maker", "Model", "Focal Length", "Aperture"],
              ["KMZ", "Helios 44-2", "58mm", "f2"],
              ["Pentax", "Super-Takumar", "28mm", "f3.5"]]


@pytest.fixture(autouse=True)
def collect_garbage_on_main_thread():
    """Closed windows are freed by the garbage collector, which can run on
    any thread. On a worker thread, tkinter waits about a second per variable
    for a main loop, which these tests don't run, and stalls the worker. So
    collect only here, after each test's app is gone."""
    gc.disable()
    yield
    gc.enable()
    gc.collect()


def make_app(tmp_path, monkeypatch, config=None, sheets=None):
    monkeypatch.setattr(app_module, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(app_module, "PRESETS_FILE", tmp_path / "presets.json")
    monkeypatch.setattr(app_module, "GOOGLE_TOKEN_FILE", tmp_path / "google_token.bin")
    monkeypatch.setattr(app_module, "SHEET_CACHE_FILE", tmp_path / "lens_sheet_cache.json")
    monkeypatch.setattr(app_module, "GOOGLE_CLIENT_FILE", tmp_path / "google_client.json")
    if sheets is not None:
        monkeypatch.setattr(app_module.CR3LensTagger, "_sheets", lambda self: sheets)
    core.write_json(tmp_path / "presets.json", {"Pentax Super-Takumar 28mm": SUPER_TAKUMAR})
    core.write_json(tmp_path / "config.json",
                    {"exiftool_path": str(tmp_path / "exiftool.exe"), **(config or {})})
    (tmp_path / "exiftool.exe").write_bytes(b"")

    a, b = tmp_path / "a.CR3", tmp_path / "b.CR3"
    for f in (a, b):
        f.write_bytes(b"")
    fake = FakeExiftool({a: {}, b: dict(HELIOS)})
    monkeypatch.setattr(app_module, "read_existing_tags", fake.read_existing_tags)
    monkeypatch.setattr(app_module, "run_exiftool", fake.run_exiftool)

    dialogs = []
    for kind in ("showinfo", "showwarning", "showerror"):
        monkeypatch.setattr(app_module.messagebox, kind,
                            lambda *args, _kind=kind, **kw: dialogs.append((_kind, args)))
    monkeypatch.setattr(app_module.messagebox, "askyesno", lambda *a, **kw: True)

    try:
        app = app_module.CR3LensTagger()
    except tk.TclError as exc:
        pytest.skip(f"Tk can't open a window here: {exc}")
    app.withdraw()
    app._add_paths([str(a), str(b)])
    return app, fake, dialogs, a, b


@pytest.fixture
def env(tmp_path, monkeypatch):
    app, fake, dialogs, a, b = make_app(tmp_path, monkeypatch)
    yield app, fake, dialogs, a, b
    app.destroy()


@pytest.fixture
def sheet_env(tmp_path, monkeypatch):
    """App with a fake Google Sheets client, the sheet not yet chosen."""
    sheets = FakeSheets(SHEET_ROWS)
    app, _fake, dialogs, _a, _b = make_app(tmp_path, monkeypatch, sheets=sheets)
    yield app, sheets, dialogs
    app.destroy()


def pump(app, until, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.update()
        if until():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for the app")


def select(app, index):
    app.file_listbox.selection_clear(0, "end")
    app.file_listbox.selection_set(index)
    app._on_file_selection_change()
    pump(app, lambda: app._autofill_after_id is None)  # debounce has fired
    time.sleep(0.05)
    pump(app, lambda: app._task_results.empty())
    app.update()


def pick_preset(app, name):
    app.preset_var.set(name)
    app._on_preset_selected()


def apply(app, dialogs):
    before = len(dialogs)
    app._apply()
    pump(app, lambda: len(dialogs) > before)
    return dialogs[-1]


def fields(app):
    return {k: v.strip() for k, v in app._field_values().items()}


def test_preset_does_not_carry_over_to_next_selection_after_apply(env):
    """Review item 2: apply a preset to A, select B -> B's own tags show."""
    app, fake, dialogs, a, b = env
    select(app, 0)
    pick_preset(app, "Pentax Super-Takumar 28mm")
    kind, _ = apply(app, dialogs)
    assert kind == "showinfo"
    assert fake.tags[a] == SUPER_TAKUMAR

    select(app, 1)
    assert fields(app) == HELIOS
    assert app.preset_var.get() == ""


def test_preset_chosen_before_selecting_stays_visible(env):
    """A preset picked (not yet applied) is kept, and stays named in the
    dropdown, when the selection changes."""
    app, _fake, _dialogs, _a, _b = env
    pick_preset(app, "Pentax Super-Takumar 28mm")
    select(app, 1)
    assert fields(app) == SUPER_TAKUMAR
    assert app.preset_var.get() == "Pentax Super-Takumar 28mm"


def test_failed_write_is_not_reported_as_success(env):
    """Review item 3: exiftool exit code 0 but the tags didn't change."""
    app, fake, dialogs, a, _b = env
    select(app, 0)
    pick_preset(app, "Pentax Super-Takumar 28mm")
    fake.ignore_writes = True
    kind, args = apply(app, dialogs)
    assert kind == "showerror"
    assert a.name in args[1]


def test_placeholder_cannot_be_saved_in_preset(env, tmp_path):
    app, _fake, dialogs, _a, _b = env
    app.lens_model_var.set("Helios 44-2 f2")
    app.lens_maker_var.set(core.BLANK_PLACEHOLDER)
    app._save_preset()
    assert dialogs[-1][0] == "showwarning"
    presets, _ = core.read_json(tmp_path / "presets.json")
    assert list(presets) == ["Pentax Super-Takumar 28mm"]


def test_inbox_polling_survives_errors(env, monkeypatch):
    """Review item 9: a failing handler must not stop later polls."""
    app, _fake, _dialogs, _a, _b = env

    class Inbox:
        calls = 0

        def get_nowait(self):
            Inbox.calls += 1
            raise OSError("disk full")

    app.instance_server = type("Server", (), {"inbox": Inbox()})()
    monkeypatch.setattr(app, "report_callback_exception", lambda *exc: None)
    app.after(0, app._poll_instance_inbox)
    pump(app, lambda: Inbox.calls >= 2, timeout=3)


# ---- Google Sheet lens list -------------------------------------------

def wait_for_sheet(app):
    pump(app, lambda: not app._sheet_fetching)


def choose_sheet(app):
    app._refresh_lens_sheet(SHEET_ID, 777, user_initiated=True)
    wait_for_sheet(app)


def focus(app):
    app._on_app_focus(type("Event", (), {"widget": app})())


def test_choosing_sheet_loads_lenses_and_remembers_it(sheet_env, tmp_path):
    app, _sheets, dialogs = sheet_env
    choose_sheet(app)
    assert dialogs == []
    assert app.lens_source == "sheet"
    assert [lens["lens_model"] for lens in app.csv_lenses] == ["KMZ Helios 44-2 f2", "Pentax Super-Takumar f3.5"]
    assert "My Lenses › Lenses (2 lenses" in app.csv_status_var.get()
    assert str(app.pick_csv_btn.cget("state")) == "normal"
    config, _ = core.read_json(tmp_path / "config.json")
    assert (config["lens_source"], config["lens_sheet_id"], config["lens_sheet_gid"]) == ("sheet", SHEET_ID, 777)
    assert core.load_sheet_cache(tmp_path / "lens_sheet_cache.json", SHEET_ID, 777)["rows"] == SHEET_ROWS


def test_failed_refresh_keeps_last_lenses_without_popup(sheet_env):
    app, sheets, dialogs = sheet_env
    choose_sheet(app)
    sheets.error = gs.Offline("Couldn't reach Google (no network).")
    app._refresh_lens_sheet(force=True)
    wait_for_sheet(app)
    assert dialogs == []
    assert len(app.csv_lenses) == 2
    assert app.csv_status_var.get().endswith("— offline")


def test_choosing_unreadable_sheet_keeps_csv(sheet_env, tmp_path):
    app, sheets, dialogs = sheet_env
    csv_path = tmp_path / "lenses.csv"
    csv_path.write_text("Pentax,Super-Takumar,28mm,f3.5\n", encoding="utf-8")
    app._load_lens_csv(csv_path)
    sheets.error = gs.GoogleError("Sheet not found. Check the link.")
    choose_sheet(app)
    assert dialogs[-1][0] == "showerror"
    assert app.lens_source == "csv"
    assert app.csv_status_var.get() == "lenses.csv (1 lenses)"
    config, _ = core.read_json(tmp_path / "config.json")
    assert config["lens_source"] == "csv"


def test_focus_refresh_is_throttled(sheet_env):
    app, sheets, _dialogs = sheet_env
    choose_sheet(app)
    sheets.rows = SHEET_ROWS + [["Canon", "FD", "50mm", "f1.4"]]
    focus(app)
    wait_for_sheet(app)
    assert sheets.calls == 1 and len(app.csv_lenses) == 2  # too soon
    app._sheet_last_fetch -= app_module.SHEET_REFRESH_INTERVAL
    focus(app)
    wait_for_sheet(app)
    assert sheets.calls == 2 and len(app.csv_lenses) == 3


def test_switching_to_csv_ignores_sheet_read_still_running(sheet_env, tmp_path):
    app, _sheets, _dialogs = sheet_env
    choose_sheet(app)
    app._refresh_lens_sheet(force=True)  # still running when the CSV loads
    csv_path = tmp_path / "lenses.csv"
    csv_path.write_text("Pentax,Super-Takumar,28mm,f3.5\n", encoding="utf-8")
    app._load_lens_csv(csv_path)
    time.sleep(0.05)
    pump(app, lambda: app._task_results.empty())
    app.update()
    assert app.lens_source == "csv"
    assert len(app.csv_lenses) == 1


def test_startup_shows_cached_sheet_then_refreshes(tmp_path, monkeypatch):
    core.write_sheet_cache(tmp_path / "lens_sheet_cache.json", SHEET_ID, 777, "My Lenses › Lenses",
                           SHEET_ROWS[:2])
    sheets = FakeSheets(SHEET_ROWS)
    app, *_ = make_app(tmp_path, monkeypatch, sheets=sheets, config={
        "lens_source": "sheet", "lens_sheet_id": SHEET_ID, "lens_sheet_gid": 777,
        "lens_sheet_name": "My Lenses › Lenses",
    })
    try:
        assert len(app.csv_lenses) == 1  # the cached copy, before Google answers
        wait_for_sheet(app)
        assert len(app.csv_lenses) == 2
        assert "updated" in app.csv_status_var.get()
    finally:
        app.destroy()


def test_startup_signed_out_keeps_cached_sheet(tmp_path, monkeypatch):
    core.write_sheet_cache(tmp_path / "lens_sheet_cache.json", SHEET_ID, 777, "My Lenses › Lenses",
                           SHEET_ROWS)
    sheets = FakeSheets(SHEET_ROWS)
    sheets.signed_in = False
    app, _fake, dialogs, *_ = make_app(tmp_path, monkeypatch, sheets=sheets, config={
        "lens_source": "sheet", "lens_sheet_id": SHEET_ID, "lens_sheet_gid": 777,
    })
    try:
        app.update()
        assert sheets.calls == 0 and dialogs == []
        assert len(app.csv_lenses) == 2
        assert "sign in again" in app.csv_status_var.get()
    finally:
        app.destroy()


def test_google_sheet_without_client_file_explains(env):
    app, _fake, dialogs, _a, _b = env
    app._choose_google_sheet()
    assert dialogs[-1][0] == "showinfo"
    assert "google_client.json" in dialogs[-1][1][1]


def drive_dialog(app, monkeypatch, *steps):
    """Open the Google Sheet window and run each step(dialog) in turn; a
    step that returns False is retried until it doesn't."""
    monkeypatch.setattr(app_module.GoogleSheetDialog, "grab_set", lambda self: None)
    todo = list(steps)
    deadline = time.monotonic() + 15  # only reached if something is stuck
    errors = []

    def tick():
        dialog = next((w for w in app.winfo_children()
                       if isinstance(w, app_module.GoogleSheetDialog)), None)
        if dialog is None:
            return
        try:
            assert time.monotonic() < deadline, "timed out"
            if todo and todo[0](dialog) is not False:
                todo.pop(0)
        except Exception as exc:
            errors.append(exc)
            dialog.destroy()
            return
        app.after(20, tick)

    app.after(20, tick)
    app._choose_google_sheet()
    assert not errors, errors
    assert not todo


def usable(dialog):
    return str(dialog.use_btn.cget("state")) == "normal"


def test_dialog_picks_sheet_and_tab(sheet_env, monkeypatch):
    app, sheets, dialogs = sheet_env
    sheets.signed_in = False
    drive_dialog(app, monkeypatch,
                 lambda d: d.pick_btn.invoke() and None,
                 usable,
                 lambda d: d.tab_var.set("Lenses"),
                 lambda d: d.use_btn.invoke() and None)
    wait_for_sheet(app)
    assert dialogs == []
    assert (app.sheet_id, app.sheet_gid) == (SHEET_ID, 777)
    assert len(app.csv_lenses) == 2


def test_dialog_failed_pick_keeps_current_sheet(sheet_env, monkeypatch):
    app, sheets, _dialogs = sheet_env
    choose_sheet(app)

    def pick_and_fail(dialog):
        sheets.error = gs.SignInCancelled("No sheet was chosen in the browser.")
        dialog.pick_btn.invoke()

    def check(dialog):
        if "No sheet was chosen" not in dialog.message_var.get():
            return False
        assert usable(dialog) and dialog.tab_var.get() == "Lenses"
        sheets.error = None
        dialog._close()

    drive_dialog(app, monkeypatch, usable, pick_and_fail, check)
    wait_for_sheet(app)
    assert (app.sheet_id, app.sheet_gid) == (SHEET_ID, 777)


def test_dialog_sign_out_keeps_last_lenses(sheet_env, monkeypatch):
    app, sheets, _dialogs = sheet_env
    choose_sheet(app)
    drive_dialog(app, monkeypatch, usable,
                 lambda d: d.sign_out_btn.invoke() and None,
                 lambda d: d.message_var.get() == "Signed out.",
                 lambda d: d._close())
    assert not sheets.signed_in
    assert len(app.csv_lenses) == 2
    assert "signed out" in app.csv_status_var.get()
