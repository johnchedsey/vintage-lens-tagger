#!/usr/bin/env python3
"""
Vintage Lens Tagger
-------------------
A small GUI tool for batch-writing lens metadata (Focal Length, Lens Maker,
Lens Model) into Canon CR3 and DNG RAW files shot with non-electronic
(manual/vintage) lenses.

Requires: exiftool (https://exiftool.org) available on PATH, or point the
tool at exiftool.exe manually (this location is remembered between runs).

Usage:
    python lens_tagger.py [FOLDER_OR_FILE ...]
    python lens_tagger.py --register     (add to Explorer right-click menu)
    python lens_tagger.py --unregister   (remove it again)
    python lens_tagger.py --version

Folders passed on the command line have their CR3/DNG files added; files are
added directly. Only one window runs at a time: launching again (e.g. from
the Explorer right-click menu) hands the paths to the window already open.

Logs (including full tracebacks for any crash) are written to:
    %APPDATA%\\CR3LensTagger\\logs\\cr3_lens_tagger.log   (Windows)
    ~/CR3LensTagger/logs/cr3_lens_tagger.log               (other platforms)
and echoed to the terminal the app was launched from.
"""

import csv
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import socket
import queue
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from pathlib import Path
import tkinter as tk
import tkinter.font
import tkinter.simpledialog
from tkinter import ttk, filedialog, messagebox

from lens_core import (
    BLANK_PLACEHOLDER,
    FIELD_LABELS,
    FIELDS,
    KEEP_PLACEHOLDER,
    build_write_args,
    check_written,
    find_exiftool,
    is_pausing_exiftool,
    load_lens_csv,
    load_sheet_cache,
    parse_exiftool_json,
    parse_lens_rows,
    placeholder_fields,
    preset_match_key,
    read_existing_tags,
    read_json,
    read_timeout,
    resolve_field,
    run_exiftool,
    update_json,
    validate_focal_length,
    verify_read_args,
    write_timeout,
    write_sheet_cache,
)
from google_sheets import (
    GoogleError,
    Offline,
    SheetsClient,
    SignInCancelled,
    SignInRequired,
    load_client,
    sheet_url,
)

APP_NAME = "Vintage Lens Tagger"
# Single source of truth for the version: the PyInstaller spec reads it from
# here too. Bump it (and CHANGELOG.md) for each release, then tag vX.Y.Z.
__version__ = "0.2.0"

# Running from source (not the built exe) is a dev copy: it's labelled
# "(dev)" and runs alongside the installed app instead of handing off to it,
# so changes can be tested without closing the installed app.
IS_DEV = not getattr(sys, "frozen", False)
VERSION_LABEL = f"v{__version__}" + (" (dev)" if IS_DEV else "")

# Settings folder keeps its original name so existing presets/config carry over.
CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "CR3LensTagger"
PRESETS_FILE = CONFIG_DIR / "presets.json"
CONFIG_FILE = CONFIG_DIR / "config.json"
LOG_DIR = CONFIG_DIR / "logs"
LOG_FILE = LOG_DIR / "cr3_lens_tagger.log"
# Google Sheets lens list: the stored (encrypted) sign-in, and the last copy
# of the sheet so the list shows at once on startup and works offline.
GOOGLE_TOKEN_FILE = CONFIG_DIR / "google_token.bin"
SHEET_CACHE_FILE = CONFIG_DIR / "lens_sheet_cache.json"
# Switching back to the app re-reads the sheet at most this often (seconds).
SHEET_REFRESH_INTERVAL = 30

RAW_EXTENSIONS = ("*.CR3", "*.cr3", "*.DNG", "*.dng")
RAW_SUFFIXES = (".cr3", ".dng")

# Folder holding bundled resources: PyInstaller's unpack dir when frozen,
# otherwise the folder this script lives in.
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
ICON_FILE = RESOURCE_DIR / "assets" / "app.ico"
# OAuth client for Google sign-in, from Google Cloud Console. Not in the
# repo (it's public): build.ps1 bundles it if it's present (see README).
GOOGLE_CLIENT_FILE = RESOURCE_DIR / "google_client.json"

# Local socket used to keep a single window open: later launches send their
# paths here instead of opening another window. Dev copies use their own
# port, so they only hand off to other dev copies, never the installed app.
IPC_HOST = "127.0.0.1"
IPC_PORT = 47814 if IS_DEV else 47813
IPC_MAGIC = b"VintageLensTagger/1\n"

# Not hardcoded to any specific user — resolves to whoever is running the
# script. Used as the starting folder for file/folder pickers.
DEFAULT_PICTURES_DIR = str(Path.home() / "Pictures")


# --------------------------------------------------------------------------
# Logging setup — file + terminal, so errors are never silently lost
# --------------------------------------------------------------------------

log = logging.getLogger("cr3_lens_tagger")


def setup_logging() -> logging.Logger:
    """Called from main(), not on import, so importing this module (e.g. in
    tests) doesn't create folders or log files."""
    logger = log
    if logger.handlers:
        return logger
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    # Keeps at most ~4 MB: the current file plus 3 older ones.
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.setLevel(logging.DEBUG)

    logger.addHandler(file_handler)

    # No stderr when launched windowless via pythonw (e.g. double-clicking
    # the .pyw launcher); the log file still captures everything.
    if sys.stderr is not None:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setFormatter(fmt)
        console_handler.setLevel(logging.DEBUG)
        logger.addHandler(console_handler)

    logger.info("=== %s %s starting (log file: %s) ===", APP_NAME, VERSION_LABEL, LOG_FILE)
    return logger


# --------------------------------------------------------------------------
# Config / preset storage
# --------------------------------------------------------------------------
# The dev and installed copies can run at the same time and share these
# files, so every change re-reads the file and changes only its own keys
# (update_json) rather than saving a whole snapshot over the other's edits.

def load_presets() -> tuple[dict, Path | None]:
    return read_json(PRESETS_FILE)


def update_presets(change) -> dict:
    return update_json(PRESETS_FILE, change)


def load_config() -> tuple[dict, Path | None]:
    return read_json(CONFIG_FILE)


def update_config(changes: dict) -> dict:
    """Set config keys (a value of None removes the key)."""
    def apply(data):
        for key, value in changes.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
    return update_json(CONFIG_FILE, apply)


# --------------------------------------------------------------------------
# High-DPI support
# --------------------------------------------------------------------------

def enable_windows_dpi_awareness():
    """Tell Windows we handle DPI scaling ourselves.

    Without this, Windows renders the window at 96 DPI and bitmap-stretches
    it on high-DPI (e.g. 4K/UHD) monitors, which makes everything blurry.
    Must be called before the Tk root window is created.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            # 1 = system DPI aware. Tk doesn't rescale on WM_DPICHANGED, so
            # per-monitor awareness would leave the window mis-sized when
            # dragged between monitors with different scaling.
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()  # pre-Windows 8.1
    except Exception:
        log.warning("Could not enable DPI awareness:\n%s", traceback.format_exc())


def set_windows_app_id():
    """Give the app its own taskbar identity (own icon/grouping, not Python's)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "VintageLensTagger.Dev" if IS_DEV else "VintageLensTagger"
        )
    except Exception:
        log.warning("Could not set AppUserModelID:\n%s", traceback.format_exc())


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def clean_cli_path(arg: str) -> str:
    """Undo a Windows quoting quirk in paths passed by Explorer.

    For a drive root Explorer runs `app.exe "D:\\"`, and the backslash before
    the closing quote escapes it, so the argument arrives as `D:"`.
    """
    arg = arg.strip()
    if arg.endswith('"'):
        arg = arg.rstrip('"')
        if len(arg) == 2 and arg[1] == ":":
            arg += "\\"
    return arg


# --------------------------------------------------------------------------
# Single instance: one window, later launches hand it their paths
# --------------------------------------------------------------------------

class InstanceServer:
    """Listens on a local socket for requests sent by later launches of the app.

    Each request is a dict {"paths": [...], "start_in": folder or None} put on
    `self.inbox`; the Tk window polls it, since Tk may only be touched from
    the main thread.
    """

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.inbox: "queue.Queue[dict]" = queue.Queue()
        threading.Thread(target=self._serve, daemon=True).start()

    @classmethod
    def try_start(cls) -> "InstanceServer | None":
        """Claim the port; returns None if another instance already holds it."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # Stops a second process binding the same port on Windows.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((IPC_HOST, IPC_PORT))
            sock.listen(128)
        except OSError:
            sock.close()
            return None
        return cls(sock)

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                with conn:
                    conn.settimeout(5)
                    data = b""
                    while chunk := conn.recv(65536):
                        data += chunk
                    if not data.startswith(IPC_MAGIC):
                        continue
                    msg = json.loads(data[len(IPC_MAGIC):].decode("utf-8"))
                    if isinstance(msg, dict):
                        start_in = msg.get("start_in")
                        self.inbox.put({
                            "paths": [str(p) for p in msg.get("paths") or []],
                            "start_in": str(start_in) if start_in else None,
                        })
                    conn.sendall(b"OK")
            except (OSError, ValueError):
                log.warning("Bad message from another instance:\n%s", traceback.format_exc())


def send_to_running_instance(paths: list[str], start_in: str | None = None) -> bool:
    """Hand a request to the window that's already open. True if it took it."""
    if sys.platform == "win32":
        try:
            import ctypes
            # We were just launched by Explorer, so we may bring windows to
            # the front; pass that right on so the open window can raise itself.
            ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        except Exception:
            pass
    try:
        with socket.create_connection((IPC_HOST, IPC_PORT), timeout=2) as conn:
            conn.settimeout(5)
            msg = {"paths": paths, "start_in": start_in}
            conn.sendall(IPC_MAGIC + json.dumps(msg).encode("utf-8"))
            conn.shutdown(socket.SHUT_WR)
            return conn.recv(16) == b"OK"
    except OSError:
        return False


# --------------------------------------------------------------------------
# Explorer right-click menu (per-user registry entries, no admin needed)
# --------------------------------------------------------------------------

CONTEXT_MENU_VERB = "VintageLensTagger"
CONTEXT_MENU_KEYS = (
    # (registry path under HKCU\Software\Classes, arguments)
    # Empty space inside a folder: open the app with the file pickers
    # starting in that folder, but don't load any files.
    (r"Directory\Background\shell", '--start-in "%V"'),
    (r"Directory\shell", '"%1"'),  # a folder's icon: load its files
    (r"SystemFileAssociations\.cr3\shell", '"%1"'),  # selected CR3 files
    (r"SystemFileAssociations\.dng\shell", '"%1"'),  # selected DNG files
)


def app_launch_command() -> tuple[str, str]:
    """(command prefix, icon path) for launching this app from Explorer."""
    if getattr(sys, "frozen", False):
        exe = sys.executable
        return f'"{exe}"', exe
    # Running from source: use pythonw so no console window appears.
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    if pythonw.exists():
        python = pythonw
    script = Path(__file__).resolve()
    icon = str(ICON_FILE) if ICON_FILE.exists() else str(python)
    return f'"{python}" "{script}"', icon


def is_context_menu_registered() -> bool:
    """True if the menu entries exist and point at this copy of the app."""
    if sys.platform != "win32":
        return False
    import winreg
    prefix, _ = app_launch_command()
    for base, menu_args in CONTEXT_MENU_KEYS:
        key = rf"Software\Classes\{base}\{CONTEXT_MENU_VERB}\command"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                value, _ = winreg.QueryValueEx(k, "")
        except OSError:
            return False
        if value != f"{prefix} {menu_args}":
            return False
    return True


def _notify_shell_of_change():
    try:
        import ctypes
        SHCNE_ASSOCCHANGED, SHCNF_IDLIST = 0x08000000, 0
        ctypes.windll.shell32.SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)
    except Exception:
        pass


def register_context_menu():
    import winreg
    prefix, icon = app_launch_command()
    for base, menu_args in CONTEXT_MENU_KEYS:
        verb_key = rf"Software\Classes\{base}\{CONTEXT_MENU_VERB}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, verb_key) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, icon)
            if base.startswith("SystemFileAssociations"):
                # Lets the verb show up for any number of selected files
                # (the default hides it past 15). Each file still gets its
                # own launch; the single-instance server gathers them.
                winreg.SetValueEx(k, "MultiSelectModel", 0, winreg.REG_SZ, "Player")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, verb_key + r"\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, f"{prefix} {menu_args}")
    _notify_shell_of_change()
    log.info("Registered Explorer right-click menu: %s", prefix)


def unregister_context_menu():
    import winreg
    for base, _ in CONTEXT_MENU_KEYS:
        verb_key = rf"Software\Classes\{base}\{CONTEXT_MENU_VERB}"
        for key in (verb_key + r"\command", verb_key):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            except FileNotFoundError:
                pass
    _notify_shell_of_change()
    log.info("Removed Explorer right-click menu entries")


class AskStringDialog(tkinter.simpledialog.Dialog):
    """Like simpledialog.askstring, but with a configurable entry width."""

    def __init__(self, parent, title, prompt, initialvalue="", width=50):
        self.prompt = prompt
        self.initialvalue = initialvalue
        self.width = width
        self.result = None
        super().__init__(parent, title)

    def body(self, master):
        ttk.Label(master, text=self.prompt).grid(row=0, column=0, sticky="w", padx=5, pady=(5, 2))
        self.entry = ttk.Entry(master, width=self.width)
        self.entry.grid(row=1, column=0, sticky="ew", padx=5, pady=(0, 5))
        self.entry.insert(0, self.initialvalue)
        self.entry.select_range(0, tk.END)
        return self.entry

    def apply(self):
        self.result = self.entry.get()


class LensPickerDialog(tk.Toplevel):
    """Searchable table of lenses from the lens list. Sets self.result to the
    chosen lens dict (or leaves it None if cancelled)."""

    COLUMNS = (
        ("maker", "Maker", 120),
        ("model", "Model", 170),
        ("focal", "Focal", 80),
        ("aperture", "Aperture", 80),
        ("mount", "Mount", 80),
        ("preset", "Saved preset", 140),
    )

    def __init__(self, parent, lenses: list[dict], presets: dict, px):
        super().__init__(parent)
        self.title("Pick lens")
        self.transient(parent)
        self.geometry(f"{px(820)}x{px(480)}")
        self.minsize(px(500), px(300))
        self.result = None
        self.lenses = lenses

        # Which CSV rows are already saved as presets (matched on the
        # values they'd write, focal length included, since one CSV can list
        # e.g. a 28mm and a 35mm f3.5 that differ only in focal length), so
        # it's obvious which still need one.
        preset_by_values = {
            preset_match_key(p.get("focal_length", ""), p.get("lens_maker", ""), p.get("lens_model", "")): name
            for name, p in presets.items()
        }
        self.preset_names = [
            preset_by_values.get(
                preset_match_key(lens["focal_length"], lens["maker"], lens["lens_model"]), ""
            )
            for lens in lenses
        ]

        # Default Treeview rows are sized for 96 DPI and clip text on
        # high-DPI displays; size them from the actual font instead.
        linespace = tkinter.font.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style(self).configure("LensPicker.Treeview", rowheight=linespace + px(6))

        search_row = ttk.Frame(self)
        search_row.pack(fill="x", padx=px(10), pady=px((10, 6)))
        ttk.Label(search_row, text="Search:").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh())
        search_entry = ttk.Entry(search_row, textvariable=self.search_var, width=40)
        search_entry.pack(side="left", fill="x", expand=True, padx=px(6))
        self.count_var = tk.StringVar()
        ttk.Label(search_row, textvariable=self.count_var).pack(side="right")

        table = ttk.Frame(self)
        table.pack(fill="both", expand=True, padx=px(10))
        scrollbar = ttk.Scrollbar(table)
        scrollbar.pack(side="right", fill="y")
        self.tree = ttk.Treeview(
            table, columns=[c[0] for c in self.COLUMNS], show="headings",
            selectmode="browse", style="LensPicker.Treeview", yscrollcommand=scrollbar.set,
        )
        for key, heading, width in self.COLUMNS:
            self.tree.heading(key, text=heading, anchor="w")
            self.tree.column(key, width=px(width), anchor="w")
        self.tree.tag_configure("odd", background="#f0f0f0")
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.config(command=self.tree.yview)
        self.tree.bind("<Double-1>", lambda _e: self._use_selected())
        self.tree.bind("<Return>", lambda _e: self._use_selected())

        btn_row = ttk.Frame(self)
        btn_row.pack(fill="x", padx=px(10), pady=px(10))
        ttk.Button(btn_row, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(btn_row, text="Use selected lens", command=self._use_selected).pack(
            side="right", padx=px(6)
        )
        ttk.Label(btn_row, text="Double-click a row to use it.").pack(side="left")

        self.bind("<Escape>", lambda _e: self.destroy())
        search_entry.bind("<Down>", lambda _e: self._focus_first_row())
        search_entry.bind("<Return>", lambda _e: self._use_selected())

        self._refresh()
        search_entry.focus_set()
        self.grab_set()
        self.wait_window()

    def _refresh(self):
        terms = self.search_var.get().lower().split()
        self.tree.delete(*self.tree.get_children())
        shown = 0
        for i, lens in enumerate(self.lenses):
            values = [lens[k] for k, _, _ in self.COLUMNS[:-1]] + [self.preset_names[i]]
            haystack = " ".join(values + [lens["lens_model"]]).lower()
            if all(t in haystack for t in terms):
                # Stripe by visible position so shading stays even while filtering
                tags = ("odd",) if shown % 2 else ()
                self.tree.insert("", "end", iid=str(i), values=values, tags=tags)
                shown += 1
        self.count_var.set(f"{shown} of {len(self.lenses)} lenses")
        children = self.tree.get_children()
        if len(children) == 1:
            self.tree.selection_set(children[0])

    def _focus_first_row(self):
        children = self.tree.get_children()
        if children:
            self.tree.focus_set()
            self.tree.selection_set(children[0])
            self.tree.focus(children[0])

    def _use_selected(self):
        selection = self.tree.selection()
        if not selection:
            return
        self.result = self.lenses[int(selection[0])]
        self.destroy()


class GoogleSheetDialog(tk.Toplevel):
    """Choose the Google Sheet (picked in the browser, which also signs in)
    and the tab holding the lens list. Sets self.result to
    (spreadsheet_id, gid), or leaves it None.

    Network work runs through the app's run_in_background, whose results
    arrive on the main thread while this dialog is open."""

    def __init__(self, parent, client: SheetsClient, sheet_id: str | None, gid: int | None,
                 run_in_background, px):
        super().__init__(parent)
        self.title("Google Sheet lens list")
        self.transient(parent)
        self.resizable(True, False)
        self.result = None
        self.client = client
        self.run_in_background = run_in_background
        self._current = (sheet_id, gid)  # the sheet in use when opened
        self._cancel_pick: threading.Event | None = None
        self._signing_out = False
        self._lookup_seq = 0
        self._sheet_id: str | None = None  # the sheet the tabs are for
        self._tabs: list[tuple[int, str]] = []

        body = ttk.Frame(self, padding=px(12))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        ttk.Label(body, text="Sheet:").grid(row=0, column=0, sticky="w", pady=px(4))
        self.sheet_var = tk.StringVar()
        ttk.Label(body, textvariable=self.sheet_var, width=40).grid(row=0, column=1, sticky="w", padx=px(6))
        self.pick_btn = ttk.Button(body, command=self._pick_or_cancel)
        self.pick_btn.grid(row=0, column=2, sticky="e")

        ttk.Label(body, text="Tab:").grid(row=1, column=0, sticky="w", pady=px(4))
        self.tab_var = tk.StringVar()
        self.tab_combo = ttk.Combobox(body, textvariable=self.tab_var, state="disabled", width=30)
        self.tab_combo.grid(row=1, column=1, sticky="w", padx=px(6))

        self.message_var = tk.StringVar()
        ttk.Label(body, textvariable=self.message_var, wraplength=px(520), justify="left").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=px((8, 0))
        )

        btn_row = ttk.Frame(body)
        btn_row.grid(row=3, column=0, columnspan=3, sticky="ew", pady=px((12, 0)))
        self.sign_out_btn = ttk.Button(btn_row, text="Sign out", command=self._sign_out)
        self.sign_out_btn.pack(side="left")
        ttk.Button(btn_row, text="Cancel", command=self._close).pack(side="right")
        self.use_btn = ttk.Button(btn_row, text="Use this sheet", command=self._use, state="disabled")
        self.use_btn.pack(side="right", padx=px(6))

        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        if sheet_id and client.signed_in:
            self._look_up(sheet_id, gid)
        elif sheet_id:
            self._clear_sheet("Not signed in to Google. Choose your sheet again to sign in.")
        else:
            self._clear_sheet("Choose the sheet with your lens list. Columns: Lens Maker, Lens Model, "
                              "Focal Length, Aperture. The app can only open the sheet you choose.")
        self._update_buttons()
        self.pick_btn.focus_set()
        self.grab_set()
        self.wait_window()

    def _update_buttons(self):
        picking = self._cancel_pick is not None
        self.pick_btn.config(text="Stop waiting" if picking else "Choose in browser...",
                             state="disabled" if self._signing_out else "normal")
        can_sign_out = self.client.signed_in and not picking and not self._signing_out
        self.sign_out_btn.config(state="normal" if can_sign_out else "disabled")

    # picking a sheet and signing out

    def _pick_or_cancel(self):
        if self._cancel_pick is not None:
            self._cancel_pick.set()
            return
        cancel = threading.Event()
        self._cancel_pick = cancel
        self._update_buttons()
        self.message_var.set("A browser window has opened. Sign in to Google there and choose "
                             "the sheet with your lens list.")

        def done(spreadsheet_id, error):
            self._cancel_pick = None
            if not self.winfo_exists():
                return
            if isinstance(error, SignInCancelled):
                self.message_var.set(str(error))
            elif error is not None:
                log.warning("Choosing a Google Sheet failed: %s", error,
                            exc_info=None if isinstance(error, GoogleError) else error)
                self.message_var.set(f"Could not choose a sheet: {error}")
            else:
                current_id, current_gid = self._current
                self._look_up(spreadsheet_id, current_gid if spreadsheet_id == current_id else None)
            self._update_buttons()

        self.run_in_background(lambda: self.client.pick_sheet(cancel), done)

    def _sign_out(self):
        self._signing_out = True
        self._clear_sheet("Signing out...")
        self._update_buttons()

        def done(_result, error):
            self._signing_out = False
            if error is not None:
                log.warning("Google sign-out failed: %s", error)
            if self.winfo_exists():
                self.message_var.set("Signed out.")
                self._update_buttons()

        self.run_in_background(self.client.sign_out, done)

    # the chosen sheet and its tabs

    def _clear_sheet(self, message: str):
        self._lookup_seq += 1  # drop any lookup still running
        self._sheet_id = None
        self._tabs = []
        self.sheet_var.set("(none chosen)")
        self.tab_var.set("")
        self.tab_combo.config(values=[], state="disabled")
        self.use_btn.config(state="disabled")
        self.message_var.set(message)

    def _look_up(self, spreadsheet_id: str, gid: int | None):
        """List the sheet's tabs, selecting tab `gid` (or the first)."""
        self._clear_sheet("Looking up the sheet...")
        seq = self._lookup_seq

        def done(result, error):
            if seq != self._lookup_seq or not self.winfo_exists():
                return
            if error is not None:
                log.warning("Could not look up Google Sheet: %s", error,
                            exc_info=None if isinstance(error, GoogleError) else error)
                self._clear_sheet(f"Could not read the sheet: {error}")
                self._update_buttons()  # in case the sign-in was dropped
                return
            title, tabs = result
            if not tabs:
                self._clear_sheet("That sheet has no tabs.")
                return
            self._sheet_id = spreadsheet_id
            self._tabs = tabs
            self.sheet_var.set(title or "(untitled)")
            self.tab_combo.config(values=[t for _, t in tabs], state="readonly")
            self.tab_var.set(dict(tabs).get(gid, tabs[0][1]))
            self.use_btn.config(state="normal")
            if self._cancel_pick is None:  # else keep the browser instructions
                self.message_var.set("Pick the tab with your lens list, then click 'Use this sheet'.")

        self.run_in_background(lambda: self.client.list_tabs(spreadsheet_id), done)

    def _use(self):
        gid = next((g for g, t in self._tabs if t == self.tab_var.get()), None)
        if self._sheet_id is None or gid is None:
            return
        self.result = (self._sheet_id, gid)
        self._close()

    def _close(self):
        if self._cancel_pick is not None:
            self._cancel_pick.set()
        self.destroy()


# --------------------------------------------------------------------------
# Main application
# --------------------------------------------------------------------------

class CR3LensTagger(tk.Tk):
    def __init__(self, instance_server: InstanceServer | None = None,
                 initial_paths: list[str] | None = None,
                 start_in: str | None = None):
        super().__init__()
        self.instance_server = instance_server
        self._pending_paths: list[str] = []
        self._pending_flush_id = None
        # Ratio of the display's DPI to the 96 DPI baseline the layout was
        # designed at; used to scale hard-coded pixel sizes. Fonts scale on
        # their own because Tk sizes them in points.
        self._ui_scale = max(1.0, self.winfo_fpixels("1i") / 96)
        self.title(f"{APP_NAME} {VERSION_LABEL}")
        if sys.platform == "win32" and ICON_FILE.exists():
            try:
                self.iconbitmap(default=str(ICON_FILE))  # also applies to dialogs
            except tk.TclError:
                log.warning("Could not load window icon %s", ICON_FILE)
        self.geometry(f"{self._px(740)}x{self._px(700)}")
        self.minsize(self._px(660), self._px(620))

        # Global safety net: any exception raised inside a Tk callback
        # (button click, etc.) lands here instead of vanishing.
        self.report_callback_exception = self._handle_callback_exception

        # Messages for the Log panel, shown once it has been built.
        startup_notes: list[str] = []

        self.config_data, _ = self._read_settings(load_config, "Settings", startup_notes)
        self.presets, _ = self._read_settings(load_presets, "Presets", startup_notes)
        self.exiftool_path = self._resolve_exiftool(startup_notes)
        self.selected_files: list[Path] = []

        # exiftool runs on worker threads so the window stays responsive;
        # they report back through this queue (Tk may only be touched from
        # the main thread).
        self._task_results: "queue.Queue" = queue.Queue()
        # Bumped whenever the selection changes, so a slow read for an
        # older selection is ignored when it finishes.
        self._autofill_seq = 0
        self._autofill_after_id = None
        self._applying = False
        self.lens_csv_path: Path | None = None
        self.csv_lenses: list[dict] = []
        # Modification time of the CSV when it was last loaded, so edits
        # made in an external program are picked up when the app regains focus.
        self._csv_mtime: float | None = None
        # Where the lens list comes from: "csv" (lens_csv_path) or "sheet"
        # (a Google Sheet tab). None until one is loaded.
        self.lens_source: str | None = None
        self.sheet_id: str | None = None
        self.sheet_gid: int | None = None
        self.sheet_name = ""  # "Spreadsheet › Tab", for the status line
        self._sheet_rows: list[list[str]] | None = None
        self._sheet_fetched_at: datetime | None = None
        # Bumped per fetch (and when switching to a CSV) so an older fetch
        # that finishes late is ignored.
        self._sheet_seq = 0
        self._sheet_fetching = False
        self._sheet_last_fetch = float("-inf")  # time.monotonic()
        self._sheet_last_error = ""
        self._sheets_client: SheetsClient | None = None

        # Start at the last folder used, falling back to this user's
        # Pictures folder (resolved dynamically, never hardcoded).
        saved_dir = self.config_data.get("last_dir")
        self.last_dir = saved_dir if saved_dir and Path(saved_dir).is_dir() else DEFAULT_PICTURES_DIR

        self._build_ui()
        self._refresh_preset_list()
        self._update_exiftool_status()
        for note in startup_notes:
            self._log(note)

        saved_csv = self.config_data.get("lens_csv_path")
        if self.config_data.get("lens_source") == "sheet" and self.config_data.get("lens_sheet_id"):
            self._start_with_saved_sheet()
        elif saved_csv and Path(saved_csv).is_file():
            self._load_lens_csv(Path(saved_csv), quiet=True)

        self.bind("<FocusIn>", self._on_app_focus)
        self.after(50, self._poll_task_results)

        if self.exiftool_path:
            log.info("Using exiftool at: %s", self.exiftool_path)
        else:
            log.warning("exiftool not found on PATH and no saved location in config.")

        if start_in:
            self._set_start_folder(start_in)
        if initial_paths:
            # Same short wait as forwarded paths, so a multi-file right-click
            # (one launch per file) is added and auto-filled as one batch.
            self._pending_paths.extend(initial_paths)
            self._pending_flush_id = self.after(300, self._flush_pending_paths)
        if self.instance_server:
            self.after(150, self._poll_instance_inbox)

    # ---- settings -------------------------------------------------------

    @staticmethod
    def _read_settings(loader, label: str, notes: list[str]) -> tuple[dict, Path | None]:
        try:
            data, moved_to = loader()
        except OSError as exc:
            log.error("%s could not be read: %s", label, exc)
            notes.append(f"WARNING: {label} could not be read ({exc}).")
            return {}, None
        if moved_to:
            notes.append(
                f"WARNING: {label} file was damaged and has been set aside as "
                f"{moved_to.name} (in {moved_to.parent}). Starting with empty {label.lower()}."
            )
        return data, moved_to

    def _save_config(self, changes: dict) -> bool:
        """Save config keys; logs instead of raising if the file can't be written."""
        try:
            self.config_data = update_config(changes)
            return True
        except OSError as exc:
            log.error("Could not save settings: %s", exc)
            self._log(f"WARNING: could not save settings ({exc}).")
            return False

    def _resolve_exiftool(self, notes: list[str]) -> str | None:
        """The saved exiftool location if it still exists, otherwise PATH."""
        saved = self.config_data.get("exiftool_path")
        if saved and not Path(saved).is_file():
            # e.g. exiftool was upgraded into a differently named folder
            log.warning("Saved exiftool location no longer exists: %s", saved)
            found = find_exiftool()
            notes.append(
                f"exiftool is no longer at {saved}."
                + (f" Using {found} instead." if found else " Click 'Locate exiftool...'.")
            )
            try:
                self.config_data = update_config({"exiftool_path": None})
            except OSError as exc:
                log.error("Could not save settings: %s", exc)
            return found
        return saved or find_exiftool()

    # ---- background tasks -----------------------------------------------

    def _run_in_background(self, work, on_done):
        """Run work() on a worker thread, then on_done(result, error) on the
        main thread; exactly one of result/error is set."""
        def runner():
            try:
                outcome = (work(), None)
            except Exception as exc:  # reported to on_done, not lost
                outcome = (None, exc)
            self._task_results.put((on_done, *outcome))
        threading.Thread(target=runner, daemon=True).start()

    def _poll_task_results(self):
        try:
            while True:
                try:
                    on_done, result, error = self._task_results.get_nowait()
                except queue.Empty:
                    break
                try:
                    on_done(result, error)
                except Exception:
                    self.report_callback_exception(*sys.exc_info())
        finally:
            self.after(50, self._poll_task_results)

    # ---- paths from other launches (Explorer right-click) ----------------

    def _poll_instance_inbox(self):
        try:
            got_message = False
            while True:
                try:
                    msg = self.instance_server.inbox.get_nowait()
                except queue.Empty:
                    break
                got_message = True
                if msg["start_in"]:
                    self._set_start_folder(msg["start_in"])
                self._pending_paths.extend(msg["paths"])
            if got_message:
                self._bring_to_front()
                # Selecting many files in Explorer sends one message per file;
                # wait for a short quiet spell so they're added as one batch.
                if self._pending_flush_id:
                    self.after_cancel(self._pending_flush_id)
                self._pending_flush_id = self.after(300, self._flush_pending_paths)
        finally:
            # Always poll again: if this stopped, later launches would still
            # get "OK" from the server but their files would never appear.
            self.after(150, self._poll_instance_inbox)

    def _set_start_folder(self, folder: str):
        """Point Add Files / Add Folder at `folder` without loading anything."""
        if not Path(folder).is_dir():
            log.info("Start folder %s doesn't exist; ignoring", folder)
            return
        self._remember_dir(folder)
        log.info("Start folder set to %s", folder)
        self._log(f"Add Files / Add Folder will open in {folder}")

    def _flush_pending_paths(self):
        self._pending_flush_id = None
        paths, self._pending_paths = self._pending_paths, []
        if paths:
            self._add_paths(paths)

    def _bring_to_front(self):
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.after(200, lambda: self.attributes("-topmost", False))
        self.focus_force()

    # ---- global error handling -----------------------------------------

    def _handle_callback_exception(self, exc_type, exc_value, exc_tb):
        message = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log.error("Unhandled error in UI callback:\n%s", message)
        self._log(f"ERROR: {exc_value}\n(See log file for full details: {LOG_FILE})")
        messagebox.showerror(
            APP_NAME,
            f"Something went wrong:\n\n{exc_value}\n\n"
            f"Full details were written to:\n{LOG_FILE}",
        )

    # ---- UI construction -------------------------------------------------

    def _px(self, value):
        """Scale a pixel size (or a (before, after) padding tuple) for the display DPI."""
        if isinstance(value, tuple):
            return tuple(round(v * self._ui_scale) for v in value)
        return round(value * self._ui_scale)

    def _build_ui(self):
        pad = {"padx": self._px(10), "pady": self._px(6)}

        # exiftool status bar
        status_frame = ttk.Frame(self)
        status_frame.pack(fill="x", **pad)
        self.exiftool_status_var = tk.StringVar()
        ttk.Label(status_frame, textvariable=self.exiftool_status_var).pack(side="left")
        ttk.Button(status_frame, text="Locate exiftool...", command=self._browse_exiftool).pack(side="right")
        # Hidden in dev copies: ticking it there would point the Explorer
        # menu at the source code instead of the installed app. (Use
        # `python lens_tagger.py --register` to do that deliberately.)
        if sys.platform == "win32" and not IS_DEV:
            self.context_menu_var = tk.BooleanVar(value=is_context_menu_registered())
            ttk.Checkbutton(
                status_frame,
                text="Show in Explorer right-click menu",
                variable=self.context_menu_var,
                command=self._toggle_context_menu,
            ).pack(side="right", padx=self._px(10))

        # File selection
        file_frame = ttk.LabelFrame(self, text="1. Select CR3 / DNG files")
        file_frame.pack(fill="both", expand=True, **pad)

        btn_row = ttk.Frame(file_frame)
        btn_row.pack(fill="x", padx=self._px(8), pady=self._px((8, 4)))
        ttk.Button(btn_row, text="Add Files...", command=self._add_files).pack(side="left")
        ttk.Button(btn_row, text="Add Folder...", command=self._add_folder).pack(side="left", padx=self._px(6))
        ttk.Button(btn_row, text="Clear List", command=self._clear_files).pack(side="left")
        self.file_count_var = tk.StringVar(value="0 files selected")
        ttk.Label(btn_row, textvariable=self.file_count_var).pack(side="right")

        list_frame = ttk.Frame(file_frame)
        list_frame.pack(fill="both", expand=True, padx=self._px(8), pady=self._px((0, 8)))
        scrollbar = ttk.Scrollbar(list_frame)
        scrollbar.pack(side="right", fill="y")
        self.file_listbox = tk.Listbox(
            list_frame, yscrollcommand=scrollbar.set, selectmode="extended", height=8,
            exportselection=False,
        )
        self.file_listbox.pack(side="left", fill="both", expand=True)
        scrollbar.config(command=self.file_listbox.yview)
        self.file_listbox.bind("<<ListboxSelect>>", self._on_file_selection_change)

        self.selection_status_var = tk.StringVar(value="0 out of 0 files will be updated")
        ttk.Label(file_frame, textvariable=self.selection_status_var).pack(
            anchor="w", padx=self._px(8), pady=self._px((0, 8))
        )

        # Preset row
        preset_frame = ttk.LabelFrame(self, text="2. Lens preset or lens list (optional)")
        preset_frame.pack(fill="x", **pad)
        preset_row = ttk.Frame(preset_frame)
        preset_row.pack(fill="x", padx=self._px(8), pady=self._px((8, 4)))
        ttk.Label(preset_row, text="Saved lens:").pack(side="left")
        self.preset_var = tk.StringVar()
        self.preset_combo = ttk.Combobox(
            preset_row, textvariable=self.preset_var, state="readonly", width=35,
            # Pick up presets saved meanwhile by the other (dev/installed) copy
            postcommand=self._reload_presets,
        )
        self.preset_combo.pack(side="left", padx=self._px(6))
        self.preset_combo.bind("<<ComboboxSelected>>", self._on_preset_selected)
        ttk.Button(preset_row, text="Save current as preset", command=self._save_preset).pack(side="left", padx=self._px(6))
        ttk.Button(preset_row, text="Update selected preset", command=self._update_preset).pack(side="left", padx=self._px(6))
        ttk.Button(preset_row, text="Delete preset", command=self._delete_preset).pack(side="left")

        csv_row = ttk.Frame(preset_frame)
        csv_row.pack(fill="x", padx=self._px(8), pady=self._px((4, 4)))
        ttk.Label(csv_row, text="Lens list:").pack(side="left")
        ttk.Button(csv_row, text="Load CSV...", command=self._browse_lens_csv).pack(side="left", padx=self._px(6))
        ttk.Button(csv_row, text="Google Sheet...", command=self._choose_google_sheet).pack(side="left")
        self.pick_csv_btn = ttk.Button(
            csv_row, text="Pick lens...", command=self._pick_from_csv, state="disabled"
        )
        self.pick_csv_btn.pack(side="left", padx=self._px(6))
        self.edit_csv_btn = ttk.Menubutton(csv_row, text="Edit list", state="disabled")
        self.edit_csv_menu = tk.Menu(
            self.edit_csv_btn, tearoff=False, postcommand=self._build_edit_csv_menu
        )
        self.edit_csv_btn["menu"] = self.edit_csv_menu
        self.edit_csv_btn.pack(side="left")
        # Own line: a sheet's name and its refresh state can be long
        self.csv_status_var = tk.StringVar(value="No lens list loaded")
        ttk.Label(preset_frame, textvariable=self.csv_status_var).pack(
            anchor="w", padx=self._px(8), pady=self._px((0, 8))
        )

        # Metadata fields
        fields_frame = ttk.LabelFrame(self, text="3. Metadata to write")
        fields_frame.pack(fill="x", **pad)
        grid = ttk.Frame(fields_frame)
        grid.pack(fill="x", padx=self._px(8), pady=self._px(8))

        ttk.Label(grid, text="Focal Length (mm):").grid(row=0, column=0, sticky="w", pady=self._px(4))
        self.focal_length_var = tk.StringVar()
        self.focal_length_combo = ttk.Combobox(grid, textvariable=self.focal_length_var, width=18)
        self.focal_length_combo.grid(row=0, column=1, sticky="w", padx=self._px(6))

        ttk.Label(grid, text="Lens Maker:").grid(row=1, column=0, sticky="w", pady=self._px(4))
        self.lens_maker_var = tk.StringVar()
        self.lens_maker_combo = ttk.Combobox(grid, textvariable=self.lens_maker_var, width=28)
        self.lens_maker_combo.grid(row=1, column=1, sticky="w", padx=self._px(6))

        ttk.Label(grid, text="Lens Model:").grid(row=2, column=0, sticky="w", pady=self._px(4))
        self.lens_model_var = tk.StringVar()
        self.lens_model_combo = ttk.Combobox(grid, textvariable=self.lens_model_var, width=38)
        self.lens_model_combo.grid(row=2, column=1, sticky="w", padx=self._px(6))

        # Which field values "follow the selection". A field whose text is
        # blank or equals the value recorded here is replaced by the next
        # autofill. Anything else (typed, or filled from a preset or the
        # CSV) is the user's choice and stays put until it has been applied;
        # after a successful apply the fields follow the selection again.
        self._autofilled_values = {"focal_length": None, "lens_maker": None, "lens_model": None}

        # On by default (a safety net); the choice is remembered.
        self.keep_backup_var = tk.BooleanVar(value=bool(self.config_data.get("keep_backup", True)))
        ttk.Checkbutton(
            fields_frame,
            text="Keep original backup files (adds _original copies)",
            variable=self.keep_backup_var,
            command=lambda: self._save_config({"keep_backup": self.keep_backup_var.get()}),
        ).pack(anchor="w", padx=self._px(8), pady=self._px((0, 8)))

        # Apply button
        apply_row = ttk.Frame(self)
        apply_row.pack(fill="x", **pad)
        self.apply_btn = ttk.Button(apply_row, text="Apply to all selected files", command=self._apply)
        self.apply_btn.pack(side="left")

        # Log output
        log_frame = ttk.LabelFrame(self, text=f"Log  (also saved to {LOG_FILE.name})")
        log_frame.pack(fill="both", expand=True, **pad)
        self.log_text = tk.Text(log_frame, height=8, wrap="word", state="disabled")
        self.log_text.pack(fill="both", expand=True, padx=self._px(8), pady=self._px(8))

    # ---- exiftool detection -----------------------------------------------

    def _update_exiftool_status(self):
        if self.exiftool_path:
            self.exiftool_status_var.set(f"exiftool: {self.exiftool_path}")
        else:
            self.exiftool_status_var.set(
                "exiftool NOT found — click 'Locate exiftool...' or install it from exiftool.org"
            )

    def _toggle_context_menu(self):
        if self.context_menu_var.get():
            register_context_menu()
            self._log(
                f"Added '{APP_NAME}' to the Explorer right-click menu for folders and "
                "CR3/DNG files. On Windows 11 it's under 'Show more options'."
            )
        else:
            unregister_context_menu()
            self._log(f"Removed '{APP_NAME}' from the Explorer right-click menu.")

    def _browse_exiftool(self):
        path = filedialog.askopenfilename(
            title="Locate exiftool.exe",
            filetypes=[("exiftool executable", "*.exe"), ("All files", "*.*")],
        )
        if path:
            if is_pausing_exiftool(path):
                messagebox.showwarning(
                    APP_NAME,
                    f"{Path(path).name} waits for a key press before it exits, so the "
                    "tagger can't use it.\n\nRename it to exiftool.exe (keep it in the "
                    "same folder as its exiftool_files folder, if it has one), then "
                    "locate it again.",
                )
                return
            self.exiftool_path = path
            self._save_config({"exiftool_path": path})
            log.info("exiftool path set and saved: %s", path)
            self._log(f"exiftool location saved: {path}")
            self._update_exiftool_status()

    # ---- file selection -----------------------------------------------

    def _remember_dir(self, folder: str):
        self.last_dir = folder
        self._save_config({"last_dir": folder})

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            title="Select CR3 / DNG files",
            initialdir=self.last_dir,
            filetypes=[
                ("RAW files (CR3, DNG)", "*.cr3 *.CR3 *.dng *.DNG"),
                ("All files", "*.*"),
            ],
        )
        for p in paths:
            path = Path(p)
            if path not in self.selected_files:
                self.selected_files.append(path)
        if paths:
            self._remember_dir(str(Path(paths[0]).parent))
        self._refresh_file_list()
        self._autofill_from_existing()

    def _add_folder(self):
        folder = filedialog.askdirectory(
            title="Select folder containing CR3/DNG files", initialdir=self.last_dir
        )
        if folder:
            self._add_paths([folder])

    def _add_paths(self, paths: list[str]):
        """Add folders (their CR3/DNG files, not subfolders) and individual files."""
        added = 0
        sources = []
        for raw in paths:
            path = Path(raw)
            if path.is_dir():
                found = []
                for pattern in RAW_EXTENSIONS:
                    found.extend(sorted(path.glob(pattern)))
                sources.append(str(path))
            elif path.is_file() and path.suffix.lower() in RAW_SUFFIXES:
                found = [path]
            else:
                log.info("Skipping %s (not a folder or CR3/DNG file)", path)
                self._log(f"Skipped {path} (not a folder or CR3/DNG file)")
                continue
            for f in found:
                if f not in self.selected_files:
                    self.selected_files.append(f)
                    added += 1
        if not paths:
            return
        first = Path(paths[0])
        if first.is_dir():
            self._remember_dir(str(first))
        elif first.parent.is_dir():
            self._remember_dir(str(first.parent))
        self._refresh_file_list()
        where = f" from {', '.join(sources)}" if sources else ""
        log.info("Added %d file(s)%s", added, where)
        self._log(f"Added {added} file(s){where}")
        self._autofill_from_existing()

    def _clear_files(self):
        self.selected_files.clear()
        self._refresh_file_list()
        # Drop any read still in progress, so it can't refill the fields.
        if self._autofill_after_id:
            self.after_cancel(self._autofill_after_id)
            self._autofill_after_id = None
        self._autofill_seq += 1

        # Clearing the list means starting over with a new batch, so the
        # tagging fields and preset from the last batch no longer apply.
        self.preset_var.set("")
        for key, var, combo in (
            ("focal_length", self.focal_length_var, self.focal_length_combo),
            ("lens_maker", self.lens_maker_var, self.lens_maker_combo),
            ("lens_model", self.lens_model_var, self.lens_model_combo),
        ):
            var.set("")
            combo["values"] = []
            self._autofilled_values[key] = None

    def _refresh_file_list(self):
        self.file_listbox.delete(0, "end")
        for path in self.selected_files:
            self.file_listbox.insert("end", str(path))
        self.file_count_var.set(f"{len(self.selected_files)} files selected")
        self._update_selection_status()

    def _on_file_selection_change(self, _event=None):
        self._update_selection_status()
        # Wait for a short pause, so shift-clicking or holding an arrow key
        # reads the files once rather than on every intermediate selection.
        if self._autofill_after_id:
            self.after_cancel(self._autofill_after_id)
        self._autofill_after_id = self.after(250, self._autofill_from_existing)

    def _update_selection_status(self):
        total = len(self.selected_files)
        indices = self.file_listbox.curselection()
        count = len(indices) if indices else total
        self.selection_status_var.set(f"{count} out of {total} files will be updated")

    def _get_active_files(self) -> list[Path]:
        """Files that will actually be written to: the highlighted subset
        of the list, or every file if nothing is highlighted."""
        indices = self.file_listbox.curselection()
        if not indices:
            return list(self.selected_files)
        return [self.selected_files[i] for i in indices]

    def _field_widgets(self):
        """(key, label, StringVar, Combobox) for each metadata field."""
        return (
            ("focal_length", FIELD_LABELS["focal_length"], self.focal_length_var, self.focal_length_combo),
            ("lens_maker", FIELD_LABELS["lens_maker"], self.lens_maker_var, self.lens_maker_combo),
            ("lens_model", FIELD_LABELS["lens_model"], self.lens_model_var, self.lens_model_combo),
        )

    def _field_values(self) -> dict[str, str]:
        return {key: var.get() for key, _label, var, _combo in self._field_widgets()}

    def _set_fields_chosen(self, values: dict[str, str]):
        """Fill the fields with values the user chose (preset or CSV row).
        Like typed text, they stay put when the selection changes."""
        for key, _label, var, _combo in self._field_widgets():
            var.set(values.get(key, ""))
            self._autofilled_values[key] = None

    def _mark_fields_following_selection(self):
        """Let the next autofill replace the current field values."""
        for key, _label, var, _combo in self._field_widgets():
            self._autofilled_values[key] = var.get()

    def _set_field(self, var: tk.StringVar, combo: ttk.Combobox, key: str,
                    display_value: str, dropdown_values: list[str]):
        """Update one field's dropdown list, and its displayed text — but
        only if the current text is blank or matches what we last set
        programmatically (so a value the user chose is left alone)."""
        combo["values"] = dropdown_values
        current = var.get()
        if not current.strip() or current == self._autofilled_values.get(key):
            var.set(display_value)
            self._autofilled_values[key] = display_value

    def _autofill_from_existing(self):
        """Read the existing tags of the active file selection (the
        highlighted subset, or all files if none are highlighted) on a
        worker thread, then fill the fields from them (_show_existing_tags)."""
        self._autofill_after_id = None
        self._autofill_seq += 1
        seq = self._autofill_seq
        active_files = self._get_active_files()
        if not self.exiftool_path or not active_files:
            self._sync_preset_label()
            return
        exiftool_path = self.exiftool_path

        def done(records, error):
            if seq != self._autofill_seq:
                return  # the selection has changed since; a newer read is coming
            if error:
                log.warning("Could not read existing metadata: %s", error)
                self._log(f"Could not read the existing tags ({error}).")
                return
            self._show_existing_tags(active_files, records)

        self._run_in_background(lambda: read_existing_tags(exiftool_path, active_files), done)

    def _show_existing_tags(self, active_files: list[Path], records: list[dict]):
        """If every file agrees, pre-fill that shared value. If files
        disagree, show '<keep>' plus a dropdown of the differing values so
        applying won't clobber files that already have good data."""
        if not records:
            return

        summary = []
        for key, label, var, combo in self._field_widgets():
            distinct = sorted({rec[key] for rec in records if rec.get(key)})
            has_blank = any(not rec.get(key) for rec in records)

            if not distinct:
                # Nothing found in this selection. If the field is still
                # showing a value we set on behalf of a previous selection,
                # clear it — but leave alone anything the user actually
                # typed themselves.
                combo["values"] = []
                current = var.get()
                if current.strip() and current == self._autofilled_values.get(key):
                    var.set("")
                    self._autofilled_values[key] = None
                continue

            if len(distinct) == 1 and not has_blank:
                # Every file agrees and none are missing the tag — just fill
                # it in. <blank> stays available to remove the tag.
                self._set_field(var, combo, key, distinct[0], distinct + [BLANK_PLACEHOLDER])
                summary.append(f"{label}={distinct[0]}")
            else:
                # Either multiple different values, or some files have a
                # value and others don't — either way this needs a choice.
                dropdown_values = [KEEP_PLACEHOLDER]
                if has_blank:
                    dropdown_values.append(BLANK_PLACEHOLDER)
                dropdown_values.extend(distinct)
                self._set_field(var, combo, key, KEEP_PLACEHOLDER, dropdown_values)
                note = f"{len(distinct)} different value(s)" + (" + some blank" if has_blank else "")
                summary.append(f"{label}=<keep> ({note})")

        if summary:
            log.info("Autofill across %d file(s): %s", len(active_files), summary)
            self._log(f"Existing metadata across selected files — {', '.join(summary)}")
        self._sync_preset_label()

    # ---- presets -----------------------------------------------

    def _refresh_preset_list(self):
        names = sorted(self.presets.keys())
        self.preset_combo["values"] = names

    def _reload_presets(self):
        try:
            self.presets, moved_to = load_presets()
        except OSError as exc:
            log.warning("Could not reload presets: %s", exc)
            return
        if moved_to:
            self._log(f"WARNING: the presets file was damaged and has been set aside as {moved_to.name}.")
        self._refresh_preset_list()

    def _modify_presets(self, change) -> bool:
        """Apply change(presets) to the presets file (re-read first, so the
        other copy's additions aren't lost). False if it couldn't be saved."""
        try:
            self.presets = update_presets(change)
        except OSError as exc:
            log.error("Could not save presets: %s", exc)
            messagebox.showerror(APP_NAME, f"Could not save presets:\n{exc}")
            return False
        self._refresh_preset_list()
        return True

    def _sync_preset_label(self):
        """Clear the preset dropdown once the fields no longer hold that
        preset's values, so a preset never looks applied when it isn't."""
        preset = self.presets.get(self.preset_var.get())
        if not preset:
            self.preset_var.set("")
            return
        current = self._field_values()
        if any(current[k].strip() != str(preset.get(k, "")).strip() for k in FIELDS):
            self.preset_var.set("")

    def _on_preset_selected(self, _event=None):
        name = self.preset_var.get()
        preset = self.presets.get(name)
        if not preset:
            return
        self._set_fields_chosen(preset)

    def _preset_values_from_fields(self, action: str) -> dict | None:
        """Field values to store in a preset, or None (after telling the
        user why) if they can't be stored."""
        values = {k: v.strip() for k, v in self._field_values().items()}
        if not values["lens_model"]:
            messagebox.showwarning(APP_NAME, f"Enter a Lens Model before {action} a preset.")
            return None
        # A preset holding <keep>/<blank> would later skip or erase that
        # tag on every file it's applied to.
        held = placeholder_fields(values)
        if held:
            messagebox.showwarning(
                APP_NAME,
                f"{', '.join(held)} still shows {KEEP_PLACEHOLDER} or {BLANK_PLACEHOLDER}. "
                f"Enter a value, or clear the field, before {action} a preset.",
            )
            return None
        if values["focal_length"]:
            error = validate_focal_length(values["focal_length"])
            if error:
                messagebox.showwarning(APP_NAME, error)
                return None
        return values

    def _save_preset(self):
        values = self._preset_values_from_fields("saving")
        if values is None:
            return
        focal, maker, model = values["focal_length"], values["lens_maker"], values["lens_model"]
        # CSV-built models already start with the maker ("Fuji Fujinon f1.8")
        if maker and model.lower().startswith(maker.lower()):
            default_name = model
        else:
            default_name = f"{maker} {model}".strip()
        name = AskStringDialog(
            self, "Save preset", "Preset name:", initialvalue=default_name, width=50
        ).result
        if name:
            name = name.strip()
        if not name:
            return
        preset = {"focal_length": focal, "lens_maker": maker, "lens_model": model}
        if not self._modify_presets(lambda presets: presets.__setitem__(name, preset)):
            return
        self.preset_var.set(name)
        log.info("Saved preset '%s': %s", name, preset)
        self._log(f"Saved preset '{name}'")

    def _update_preset(self):
        name = self.preset_var.get()
        if not name or name not in self.presets:
            messagebox.showwarning(APP_NAME, "Select a preset from the dropdown to update.")
            return
        values = self._preset_values_from_fields("updating")
        if values is None:
            return
        if not messagebox.askyesno(APP_NAME, f"Overwrite preset '{name}' with the current field values?"):
            return
        if not self._modify_presets(lambda presets: presets.__setitem__(name, values)):
            return
        log.info("Updated preset '%s': %s", name, values)
        self._log(f"Updated preset '{name}'")

    def _delete_preset(self):
        name = self.preset_var.get()
        if not name or name not in self.presets:
            return
        if not messagebox.askyesno(APP_NAME, f"Delete preset '{name}'?"):
            return
        if not self._modify_presets(lambda presets: presets.pop(name, None)):
            return
        self.preset_var.set("")
        log.info("Deleted preset '%s'", name)
        self._log(f"Deleted preset '{name}'")

    # ---- lens list (CSV or Google Sheet) ----------------------------------

    def _browse_lens_csv(self):
        saved = self.lens_csv_path or self.config_data.get("lens_csv_path")
        initial = Path(saved).parent if saved else self.last_dir
        path = filedialog.askopenfilename(
            title="Select lens list CSV",
            initialdir=initial,
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if path:
            self._load_lens_csv(Path(path))

    def _load_lens_csv(self, path: Path, quiet: bool = False):
        try:
            lenses = load_lens_csv(path)
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            log.warning("Could not read lens CSV %s: %s", path, exc)
            if not quiet:
                messagebox.showerror(APP_NAME, f"Could not read the CSV:\n{exc}")
            return
        if not lenses:
            if not quiet:
                messagebox.showwarning(
                    APP_NAME,
                    "No lenses found. Expected columns: Lens Maker, Lens Model, "
                    "Focal Length, Aperture.",
                )
            return
        if self.lens_source == "sheet":
            log.info("Switched lens list from Google Sheet to CSV")
        self._sheet_seq += 1  # a sheet fetch still running no longer applies
        self._sheet_fetching = False
        self.lens_source = "csv"
        self.lens_csv_path = path
        self._csv_mtime = self._get_mtime(path)
        self._save_config({"lens_csv_path": str(path), "lens_source": "csv"})
        self._show_lenses(lenses, f"{path.name} ({len(lenses)} lenses)")
        log.info("Loaded %d lens(es) from %s", len(lenses), path)
        self._log(f"Loaded {len(lenses)} lens(es) from {path.name}")

    def _show_lenses(self, lenses: list[dict], status: str):
        self.csv_lenses = lenses
        self.csv_status_var.set(status)
        self.pick_csv_btn.config(state="normal" if lenses else "disabled")
        self.edit_csv_btn.config(state="normal")

    @staticmethod
    def _get_mtime(path: Path) -> float | None:
        try:
            return path.stat().st_mtime
        except OSError:
            return None

    def _on_app_focus(self, event):
        # FocusIn fires for every widget; only react when the app as a whole
        # comes back to the foreground (e.g. after editing the list elsewhere).
        if event.widget is not self:
            return
        if self.lens_source == "sheet":
            self._refresh_lens_sheet()
            return
        if not self.lens_csv_path:
            return
        mtime = self._get_mtime(self.lens_csv_path)
        if mtime is None or mtime == self._csv_mtime:
            return
        # Record it first so a broken edit only produces one error popup
        self._csv_mtime = mtime
        log.info("Lens CSV changed on disk, reloading: %s", self.lens_csv_path)
        self._load_lens_csv(self.lens_csv_path)

    def _build_edit_csv_menu(self):
        menu = self.edit_csv_menu
        menu.delete(0, "end")
        if self.lens_source == "sheet":
            menu.add_command(label="Open sheet in browser", command=self._open_sheet_in_browser)
            menu.add_command(label="Refresh now", command=lambda: self._refresh_lens_sheet(user_initiated=True))
            return
        default_label = "Open in Windows default app" if os.name == "nt" else "Open in default app"
        menu.add_command(label=default_label, command=self._open_csv_default)
        editor = self.config_data.get("csv_editor_path")
        if editor:
            menu.add_command(
                label=f"Open with {Path(editor).stem}",
                command=lambda: self._open_csv_with(editor),
            )
        menu.add_command(label="Open with another program...", command=self._choose_csv_editor)

    # Google Sheet

    def _sheets(self) -> SheetsClient | None:
        """The Google Sheets client, or None if this build has no OAuth
        client file. Created on first use, so the stored sign-in is only
        read when a sheet is actually used."""
        if self._sheets_client is None:
            client = load_client(GOOGLE_CLIENT_FILE)
            if client is None:
                return None
            self._sheets_client = SheetsClient(client, GOOGLE_TOKEN_FILE)
        return self._sheets_client

    def _choose_google_sheet(self):
        client = self._sheets()
        if client is None:
            log.warning("Google Sheet chosen, but %s is missing or invalid", GOOGLE_CLIENT_FILE)
            messagebox.showinfo(
                APP_NAME,
                "Google Sheets isn't set up in this copy of the app: it needs a "
                "google_client.json from Google Cloud Console.\n\n"
                "See 'Google Sheets lens list' in the README.",
            )
            return
        dialog = GoogleSheetDialog(self, client, self.sheet_id, self.sheet_gid,
                                   self._run_in_background, self._px)
        if dialog.result:
            spreadsheet_id, gid = dialog.result
            self._refresh_lens_sheet(spreadsheet_id, gid, user_initiated=True)
        elif self.lens_source == "sheet":
            # They may have signed in or out in the dialog
            if client.signed_in:
                self._refresh_lens_sheet(force=True)
            else:
                self._show_sheet_status("signed out of Google")

    def _start_with_saved_sheet(self):
        """On startup: show the cached copy at once, then refresh it."""
        self.lens_source = "sheet"
        self.sheet_id = self.config_data["lens_sheet_id"]
        self.sheet_gid = self.config_data.get("lens_sheet_gid")
        self.sheet_name = self.config_data.get("lens_sheet_name", "")
        cache = load_sheet_cache(SHEET_CACHE_FILE, self.sheet_id, self.sheet_gid)
        if cache:
            self._sheet_rows = cache["rows"]
            self.sheet_name = cache.get("name") or self.sheet_name
            try:
                self._sheet_fetched_at = datetime.fromisoformat(cache.get("fetched_at", ""))
            except ValueError:
                self._sheet_fetched_at = None
        self._show_sheet_status("loading...")
        self._refresh_lens_sheet(force=True)

    def _show_sheet_status(self, note: str = ""):
        """Show the current sheet's lenses (from the last successful read),
        with a note such as why it couldn't be refreshed."""
        lenses = parse_lens_rows(self._sheet_rows) if self._sheet_rows is not None else []
        name = self.sheet_name or "Google Sheet"
        status = f"Google Sheet: {name} ({len(lenses)} lenses"
        if self._sheet_fetched_at and note:
            status += f", copy from {self._sheet_fetched_at:%b %d %H:%M}"
        status += ")"
        if note:
            status += f" — {note}"
        self._show_lenses(lenses, status)

    def _refresh_lens_sheet(self, spreadsheet_id: str | None = None, gid: int | None = None,
                            user_initiated: bool = False, force: bool = False):
        """Read the sheet in the background. With an id, that sheet becomes
        the lens list once it has been read successfully; without one, the
        current sheet is re-read (at most every SHEET_REFRESH_INTERVAL
        seconds unless forced or user_initiated). Only user_initiated reads
        show popups; the rest report in the status line and the log."""
        switching = spreadsheet_id is not None
        if not switching:
            if self.lens_source != "sheet" or not self.sheet_id:
                return
            if not (user_initiated or force):
                if self._sheet_fetching:
                    return
                if time.monotonic() - self._sheet_last_fetch < SHEET_REFRESH_INTERVAL:
                    return
            spreadsheet_id, gid = self.sheet_id, self.sheet_gid
        client = self._sheets()
        if client is None:
            self._sheet_fetch_failed(
                GoogleError("Google Sheets isn't set up in this copy of the app (see the README)."),
                user_initiated)
            return
        if not client.signed_in and not user_initiated:
            self._sheet_fetch_failed(SignInRequired("Not signed in to Google."), False)
            return

        self._sheet_seq += 1
        seq = self._sheet_seq
        self._sheet_fetching = True
        self._sheet_last_fetch = time.monotonic()
        log.info("Reading Google Sheet %s (tab %s)", spreadsheet_id, gid)

        def done(sheet, error):
            if seq != self._sheet_seq:
                return  # superseded by a later read, or switched to a CSV
            self._sheet_fetching = False
            if error is not None:
                self._sheet_fetch_failed(error, user_initiated)
                return
            self._sheet_fetched(sheet, switching, user_initiated)

        self._run_in_background(lambda: client.fetch_rows(spreadsheet_id, gid), done)

    def _sheet_fetched(self, sheet, switching: bool, user_initiated: bool):
        name = f"{sheet.title} › {sheet.tab}" if sheet.title else sheet.tab
        lenses = parse_lens_rows(sheet.rows)
        if not lenses:
            message = (f"No lenses found in '{name}'. Expected columns: Lens Maker, "
                       "Lens Model, Focal Length, Aperture.")
            log.warning(message)
            if user_initiated:
                messagebox.showwarning(APP_NAME, message)
            if not switching:
                self._show_sheet_status("no lenses found in the sheet")
            return
        changed = (switching or self.lens_source != "sheet" or sheet.rows != self._sheet_rows
                   or name != self.sheet_name)
        self.lens_source = "sheet"
        self.sheet_id, self.sheet_gid, self.sheet_name = sheet.spreadsheet_id, sheet.gid, name
        self._sheet_rows = sheet.rows
        self._sheet_fetched_at = datetime.now()
        self._sheet_last_error = ""
        if switching:
            self._save_config({
                "lens_source": "sheet",
                "lens_sheet_id": sheet.spreadsheet_id,
                "lens_sheet_gid": sheet.gid,
                "lens_sheet_name": name,
            })
        try:
            write_sheet_cache(SHEET_CACHE_FILE, sheet.spreadsheet_id, sheet.gid, name, sheet.rows)
        except OSError as exc:
            log.warning("Could not save lens sheet cache: %s", exc)
        self._show_lenses(lenses, f"Google Sheet: {name} ({len(lenses)} lenses, "
                                  f"updated {self._sheet_fetched_at:%H:%M})")
        if changed or user_initiated:
            log.info("Loaded %d lens(es) from Google Sheet %s", len(lenses), name)
            self._log(f"Loaded {len(lenses)} lens(es) from Google Sheet {name}")

    def _sheet_fetch_failed(self, error: BaseException, user_initiated: bool):
        if isinstance(error, GoogleError):
            log.warning("Could not read Google Sheet: %s", error)
        else:
            log.error("Could not read Google Sheet", exc_info=error)
        if isinstance(error, SignInRequired):
            note = "sign in again with 'Google Sheet...'"
        elif isinstance(error, Offline):
            note = "offline"
        else:
            note = "could not refresh (see Log)"
        message = str(error)
        if user_initiated:
            extra = "\n\nUse 'Google Sheet...' to sign in." if isinstance(error, SignInRequired) else ""
            messagebox.showerror(APP_NAME, f"Could not read the Google Sheet:\n{message}{extra}")
        elif message != self._sheet_last_error:
            self._log(f"Google Sheet not refreshed: {message}")
        self._sheet_last_error = message
        if self.lens_source == "sheet":
            self._show_sheet_status(note)

    def _open_sheet_in_browser(self):
        if not self.sheet_id:
            return
        webbrowser.open(sheet_url(self.sheet_id, self.sheet_gid))
        self._log("Opened the lens sheet in your browser — changes load when you return here")

    def _csv_to_edit(self) -> Path | None:
        if self.lens_csv_path and self.lens_csv_path.is_file():
            return self.lens_csv_path
        messagebox.showerror(APP_NAME, f"The lens CSV could not be found:\n{self.lens_csv_path}")
        return None

    def _open_csv_default(self):
        path = self._csv_to_edit()
        if not path:
            return
        try:
            if os.name == "nt":
                os.startfile(path)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
        except OSError as exc:
            log.warning("Could not open %s in default app: %s", path, exc)
            messagebox.showerror(
                APP_NAME,
                f"Could not open the CSV in the default app:\n{exc}\n\n"
                "Try 'Open with another program...' instead.",
            )
            return
        log.info("Opened lens CSV in default app: %s", path)
        self._log(f"Opened {path.name} for editing — changes load when you return here")

    def _open_csv_with(self, editor: str):
        path = self._csv_to_edit()
        if not path:
            return
        try:
            subprocess.Popen([editor, str(path)])
        except OSError as exc:
            log.warning("Could not open %s with %s: %s", path, editor, exc)
            messagebox.showerror(APP_NAME, f"Could not start {editor}:\n{exc}")
            return
        log.info("Opened lens CSV with %s: %s", editor, path)
        self._log(f"Opened {path.name} in {Path(editor).stem} — changes load when you return here")

    def _choose_csv_editor(self):
        filetypes = [("Programs", "*.exe"), ("All files", "*.*")] if os.name == "nt" else [("All files", "*")]
        editor = filedialog.askopenfilename(title="Choose a program to edit the CSV", filetypes=filetypes)
        if not editor:
            return
        self._save_config({"csv_editor_path": editor})
        log.info("CSV editor set and saved: %s", editor)
        self._open_csv_with(editor)

    def _pick_from_csv(self):
        if not self.csv_lenses:
            return
        self._reload_presets()  # so the "Saved preset" column is current
        lens = LensPickerDialog(self, self.csv_lenses, self.presets, self._px).result
        if not lens:
            return
        # The fields no longer reflect whichever preset was showing
        self.preset_var.set("")
        self._set_fields_chosen({
            "focal_length": lens["focal_length"],
            "lens_maker": lens["maker"],
            "lens_model": lens["lens_model"],
        })
        log.info("Filled fields from CSV row: %s", lens)
        self._log(f"Filled from lens list: {lens['lens_model']} ({lens['focal']})")
        if lens["is_zoom"]:
            self._log(
                f"Note: {lens['focal']} is a zoom — Focal Length was set to the wide end; "
                "edit it to match the shots if needed."
            )

    # ---- apply -----------------------------------------------

    def _log(self, message: str):
        self.log_text.config(state="normal")
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.insert("end", f"[{timestamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _apply(self):
        if self._applying:
            return
        if not self.exiftool_path:
            messagebox.showerror(APP_NAME, "exiftool was not found. Click 'Locate exiftool...' first.")
            return
        if not self.selected_files:
            messagebox.showwarning(APP_NAME, "Select at least one CR3/DNG file first.")
            return

        active_files = self._get_active_files()
        if not active_files:
            messagebox.showwarning(APP_NAME, "No files are selected to update.")
            return

        actions = {key: resolve_field(value) for key, value in self._field_values().items()}
        # {field: value to write, or "" to clear}; fields not in it are left alone
        plan = {key: value for key, (action, value) in actions.items() if action in ("write", "clear")}

        if not plan:
            messagebox.showwarning(
                APP_NAME,
                "Fill in at least one of Focal Length, Lens Maker, or Lens Model "
                f"(or pick a value from the dropdown instead of leaving it on {KEEP_PLACEHOLDER}).",
            )
            return

        if plan.get("focal_length"):
            error = validate_focal_length(plan["focal_length"])
            if error:
                messagebox.showerror(APP_NAME, error)
                return
        if any(ch in value for value in plan.values() for ch in "\r\n"):
            messagebox.showerror(APP_NAME, "Remove the line breaks from the fields first.")
            return

        def labels(wanted: str) -> str:
            return ", ".join(FIELD_LABELS[k] for k, (action, _) in actions.items() if action == wanted)

        if labels("keep"):
            self._log(f"Leaving unchanged (selection had differing values): {labels('keep')}")
        if labels("empty"):
            self._log(f"Leaving unchanged (field left empty): {labels('empty')}")
        if labels("clear"):
            self._log(f"Clearing (blanking) on all selected files: {labels('clear')}")

        args = build_write_args(plan, keep_backup=self.keep_backup_var.get())
        exiftool_path = self.exiftool_path
        count = len(active_files)

        self._applying = True
        self.apply_btn.config(state="disabled")
        log.info("Applying metadata to %d file(s): %s (backup: %s)",
                 count, plan, self.keep_backup_var.get())
        self._log(f"Running exiftool on {count} file(s)...")

        def work() -> dict:
            outcome = {"write": None, "write_error": None, "records": None, "verify_error": None}
            try:
                outcome["write"] = run_exiftool(exiftool_path, args, active_files, timeout=write_timeout(count))
            except OSError as exc:
                outcome["write_error"] = exc  # exiftool didn't start: nothing to check
                return outcome
            except subprocess.SubprocessError as exc:
                outcome["write_error"] = exc  # timed out: some files may be written
            # Always read the files back, even if exiftool reported an error:
            # in a partly failed batch that's how we know which files were written.
            try:
                result = run_exiftool(exiftool_path, verify_read_args(plan), active_files,
                                      timeout=read_timeout(count))
                outcome["records"] = parse_exiftool_json(result.stdout)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                outcome["verify_error"] = exc
            return outcome

        self._run_in_background(
            work, lambda outcome, error: self._finish_apply(active_files, plan, outcome, error)
        )

    def _finish_apply(self, files: list[Path], plan: dict[str, str], outcome: dict | None, error):
        """Report how the write went, based on what is actually in each file
        now rather than on exiftool's exit code."""
        self._applying = False
        self.apply_btn.config(state="normal")
        if error:
            raise error  # a bug in the worker; shown by the callback error handler

        write_error = outcome["write_error"]
        if isinstance(write_error, OSError):
            log.error("Failed to launch exiftool: %s", write_error)
            self._log(f"ERROR: could not launch exiftool ({write_error}).")
            messagebox.showerror(APP_NAME, f"Could not launch exiftool:\n{write_error}")
            return
        if write_error:
            log.error("exiftool did not finish: %s", write_error)
            self._log(f"ERROR: exiftool did not finish ({write_error}). Checking which files were written...")

        write = outcome["write"]
        if write:
            if write.stdout.strip():
                log.info("exiftool stdout: %s", write.stdout.strip())
                self._log(write.stdout.strip())
            if write.stderr.strip():
                log.warning("exiftool stderr: %s", write.stderr.strip())
                self._log(write.stderr.strip())
            if write.returncode != 0:
                log.error("exiftool exited with code %d", write.returncode)
                self._log(f"exiftool exited with code {write.returncode}")

        if outcome["records"] is None:
            log.error("Verification read failed: %s", outcome["verify_error"])
            self._log(f"ERROR: could not read the files back to check them ({outcome['verify_error']}).")
            messagebox.showerror(
                APP_NAME,
                "The files could not be read back, so it isn't known whether the "
                "metadata was written. See the log for details.",
            )
            return

        results = check_written(outcome["records"], files, plan)
        failed = {f: problems for f, problems in results.items() if problems}
        self._log("--- Verification (what's actually in each file now) ---")
        for f, problems in results.items():
            if problems:
                self._log(f"NOT OK  {f.name}: {'; '.join(problems)}")
                log.warning("Verification failed for %s: %s", f, problems)
            elif len(files) <= 25:  # keep the panel readable for big batches
                self._log(f"OK  {f.name}")
        verified = len(files) - len(failed)
        self._log(f"--- {verified} of {len(files)} file(s) verified ---")
        log.info("Verified %d of %d file(s)", verified, len(files))

        if not failed:
            # The fields now describe these files, so let them follow the
            # selection again: selecting other files shows those files' tags.
            self._mark_fields_following_selection()
            messagebox.showinfo(APP_NAME, f"Metadata written and verified in {verified} file(s).")
            return
        names = [f.name for f in failed][:10]
        if len(failed) > 10:
            names.append(f"...and {len(failed) - 10} more")
        messagebox.showerror(
            APP_NAME,
            f"{len(failed)} of {len(files)} file(s) don't contain the expected metadata:\n\n"
            + "\n".join(names)
            + "\n\nThe log shows what each of them contains.",
        )


def main(argv: list[str] | None = None):
    args = sys.argv[1:] if argv is None else argv
    setup_logging()

    if "--version" in args:
        # Windowed exe has no console, so show it in a dialog as well.
        print(f"{APP_NAME} {VERSION_LABEL}")
        if sys.stdout is None:
            messagebox.showinfo(APP_NAME, f"{APP_NAME} {VERSION_LABEL}")
        return

    if "--register" in args or "--unregister" in args:
        try:
            if "--unregister" in args:
                unregister_context_menu()
            else:
                register_context_menu()
        except Exception:
            log.critical("Explorer menu change failed:\n%s", traceback.format_exc())
            sys.exit(1)
        return

    start_in = None
    paths = []
    rest = iter(args)
    for arg in rest:
        if arg == "--start-in":
            folder = next(rest, "")
            start_in = clean_cli_path(folder) if folder.strip() else None
        elif arg.strip():
            paths.append(clean_cli_path(arg))
    log.info("Launched with %d path(s), start folder: %s", len(paths), start_in)

    # Become the one open window, or hand our paths to the one already open.
    # When many files are right-clicked at once Explorer starts one copy per
    # file, all racing to be first, so losers retry briefly while the winner
    # gets its socket up.
    server = InstanceServer.try_start()
    if server is None:
        for _ in range(25):
            if send_to_running_instance(paths, start_in):
                log.info("Handed paths to the running window; exiting")
                return
            server = InstanceServer.try_start()
            if server is not None:
                break
            time.sleep(0.2)
        else:
            log.warning("Another instance holds the port but isn't answering; opening anyway")

    try:
        enable_windows_dpi_awareness()
        set_windows_app_id()
        app = CR3LensTagger(instance_server=server, initial_paths=paths, start_in=start_in)
        app.mainloop()
    except Exception as exc:
        log.critical("Fatal error during startup:\n%s", traceback.format_exc())
        # When launched windowless there's no console to show the traceback,
        # so surface it in a dialog too.
        messagebox.showerror(
            APP_NAME,
            f"Could not start:\n\n{exc}\n\nFull details were written to:\n{LOG_FILE}",
        )
        raise


if __name__ == "__main__":
    if sys.version_info < (3, 10):
        print("This tool requires Python 3.10 or newer (uses 'str | None' type hints).")
        sys.exit(1)

    main()
