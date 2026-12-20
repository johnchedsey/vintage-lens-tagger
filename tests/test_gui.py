"""Regression tests that drive the real window, with exiftool replaced by an
in-memory fake. Skipped where Tk can't open a window."""

import time
import tkinter as tk
from pathlib import Path

import pytest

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


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(app_module, "PRESETS_FILE", tmp_path / "presets.json")
    core.write_json(tmp_path / "presets.json", {"Pentax Super-Takumar 28mm": SUPER_TAKUMAR})
    core.write_json(tmp_path / "config.json", {"exiftool_path": str(tmp_path / "exiftool.exe")})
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
    yield app, fake, dialogs, a, b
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
