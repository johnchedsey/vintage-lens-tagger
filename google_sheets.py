"""
Google sign-in and Google Sheets reading for the lens list.

Standard library only (urllib, http.server, ctypes), so the app keeps
building without extra packages. Nothing here imports tkinter or touches
the disk on import; network calls go through a `transport` function that
tests replace.

Signing in and choosing a sheet are one step: Google's "installed app" OAuth
flow with the Google Picker switched on. The browser is sent to Google, the
user signs in and picks a spreadsheet, and Google redirects back to a
one-shot server on 127.0.0.1 with the file's id and a code that is swapped
for tokens (with PKCE, so an intercepted code is useless on its own). The
app can only open files picked this way. Only the refresh token is stored,
encrypted with Windows DPAPI so only this Windows user can read it.
https://developers.google.com/workspace/drive/picker/guides/overview-desktop
"""

import base64
import ctypes
import hashlib
import http.client
import http.server
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("cr3_lens_tagger")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"

# Access to only the files the user picks. The Picker allows no other scope
# alongside it (so no account email). It would permit editing those files,
# but this module only ever reads.
SCOPE = "https://www.googleapis.com/auth/drive.file"
SHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"

SIGN_IN_TIMEOUT = 300  # seconds to wait for the browser to come back
HTTP_TIMEOUT = 20


class GoogleError(Exception):
    """A failure with a message fit to show the user."""


class SignInRequired(GoogleError):
    """Not signed in, or Google no longer accepts the stored sign-in."""


class SignInCancelled(GoogleError):
    pass


class Offline(GoogleError):
    """Google couldn't be reached (no network, DNS, timeout)."""


# --------------------------------------------------------------------------
# Client config and sheet link
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ClientConfig:
    client_id: str
    client_secret: str


def load_client(path: Path) -> ClientConfig | None:
    """Read the OAuth client file downloaded from Google Cloud Console
    (type "Desktop app"). Returns None if it's missing or unusable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("Could not read Google client file %s: %s", path, exc)
        return None
    info = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(info, dict) or not info.get("client_id") or not info.get("client_secret"):
        log.warning("%s is not a Google 'Desktop app' OAuth client file", path)
        return None
    return ClientConfig(info["client_id"], info["client_secret"])


def sheet_url(spreadsheet_id: str, gid: int | None = None) -> str:
    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
    return url + (f"#gid={gid}" if gid is not None else "")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def default_transport(request: urllib.request.Request) -> tuple[int, bytes]:
    """Send a request; returns (status, body) for any HTTP answer, and
    raises Offline if Google couldn't be reached at all."""
    try:
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read()
    except (OSError, http.client.HTTPException) as exc:  # URLError is an OSError
        reason = getattr(exc, "reason", exc)
        raise Offline(f"Couldn't reach Google ({reason}).") from exc


def _call(transport, url: str, form: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, body = transport(urllib.request.Request(url, data=data, headers=headers))
    try:
        parsed = json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def _api_message(data: dict) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("status") or "")
    return str(data.get("error_description") or err or "")


# --------------------------------------------------------------------------
# OAuth sign-in
# --------------------------------------------------------------------------

@dataclass
class Tokens:
    refresh_token: str
    access_token: str = ""
    expires_at: float = 0.0  # time.time() after which access_token is stale


def make_pkce() -> tuple[str, str]:
    """(code_verifier, code_challenge) for PKCE with S256."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_auth_url(client: ClientConfig, redirect_uri: str, state: str, challenge: str) -> str:
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",  # ask for a refresh token
        "prompt": "consent",       # required by the Picker
        "trigger_onepick": "true",  # show the Picker
        "mimetypes": SHEET_MIME_TYPE,
    })


_DONE_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Vintage Lens Tagger</title></head>
<body style="font-family: Segoe UI, sans-serif; margin: 3em">
<h2>{heading}</h2><p>You can close this tab. Go back to Vintage Lens Tagger to continue.</p>
</body></html>"""


class RedirectCatcher:
    """One-shot local web server that receives Google's redirect.
    Requests without the expected `state` are answered and ignored, so a
    stray or forged request can't end the sign-in. Each connection gets its
    own thread: browsers open spare connections and send nothing on them,
    which would otherwise block the real redirect (and shutting down)."""

    def __init__(self, state: str):
        self.state = state
        self.result: dict | None = None
        self._got_it = threading.Event()
        catcher = self

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 10  # seconds before dropping a silent connection

            def do_GET(self):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                params = {k: v[0] for k, v in query.items()}
                if params.get("state") != catcher.state:
                    self.send_error(400)
                    return
                ok = "code" in params and "picked_file_ids" in params
                heading = "Google Sheet chosen." if ok else "No sheet was chosen."
                body = _DONE_PAGE.format(heading=heading).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                catcher.result = params
                catcher._got_it.set()

            def log_request(self, code="-", size="-"):
                # Not the request line: it holds the authorization code
                log.debug("Sign-in redirect server: %s answered %s", self.command, code)

            def log_message(self, fmt, *args):
                log.debug("Sign-in redirect server: " + fmt, *args)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2},
                         daemon=True).start()

    def wait(self, cancel: threading.Event | None, timeout: float) -> dict:
        """The redirect's query parameters. Raises SignInCancelled if
        `cancel` is set or nothing arrives within `timeout` seconds."""
        deadline = time.monotonic() + timeout
        try:
            while not self._got_it.wait(0.2):
                if cancel is not None and cancel.is_set():
                    raise SignInCancelled("Sign-in was cancelled.")
                if time.monotonic() > deadline:
                    raise SignInCancelled("Sign-in timed out. Try again.")
            return self.result
        finally:
            self.close()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def pick_sheet(client: ClientConfig, cancel: threading.Event | None = None,
               open_browser=webbrowser.open, transport=default_transport,
               timeout: float = SIGN_IN_TIMEOUT, revoke_if_cancelled: bool = True) -> tuple[Tokens, str]:
    """Have the user sign in and pick a spreadsheet in the browser. Returns
    the new tokens and the spreadsheet's id. Blocks until the browser comes
    back, so call it from a worker thread.

    Revoking a token cancels all of the app's access to that account, so
    pass revoke_if_cancelled=False if an earlier sign-in is still in use."""
    state = secrets.token_urlsafe(24)
    verifier, challenge = make_pkce()
    catcher = RedirectCatcher(state)
    try:
        url = build_auth_url(client, catcher.redirect_uri, state, challenge)
        if not open_browser(url):
            raise GoogleError("Could not open a web browser to sign in.")
    except BaseException:
        catcher.close()
        raise
    params = catcher.wait(cancel, timeout)
    if "code" not in params:
        error = params.get("error", "unknown error")
        if error == "access_denied":
            raise SignInCancelled("Sign-in was cancelled in the browser.")
        raise GoogleError(f"Google sign-in failed ({error}).")
    spreadsheet_id = params.get("picked_file_ids", "").split(",")[0].strip()
    if not spreadsheet_id:
        raise SignInCancelled("No sheet was chosen in the browser.")

    status, data = _call(transport, TOKEN_URL, {
        "code": params["code"],
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "redirect_uri": catcher.redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    })
    if status != 200:
        raise GoogleError(f"Google sign-in failed ({status}: {_api_message(data)}).")
    if not data.get("refresh_token"):
        raise GoogleError("Google didn't return a refresh token. Try signing in again.")
    tokens = Tokens(
        refresh_token=data["refresh_token"],
        access_token=data.get("access_token", ""),
        expires_at=time.time() + float(data.get("expires_in", 0)) - 60,
    )
    if cancel is not None and cancel.is_set():  # cancelled during the exchange
        if revoke_if_cancelled:
            revoke(tokens, transport)
        raise SignInCancelled("Sign-in was cancelled.")
    return tokens, spreadsheet_id


def refresh_access_token(client: ClientConfig, tokens: Tokens, transport=default_transport) -> None:
    """Get a fresh access token into `tokens`. Raises SignInRequired if
    Google has revoked or expired the sign-in."""
    status, data = _call(transport, TOKEN_URL, {
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "refresh_token": tokens.refresh_token,
        "grant_type": "refresh_token",
    })
    if status in (400, 401) and data.get("error") in ("invalid_grant", "unauthorized_client"):
        raise SignInRequired("Google sign-in has expired. Sign in again.")
    if status != 200 or not data.get("access_token"):
        raise GoogleError(f"Google sign-in failed ({status}: {_api_message(data)}).")
    tokens.access_token = data["access_token"]
    tokens.expires_at = time.time() + float(data.get("expires_in", 0)) - 60


def revoke(tokens: Tokens, transport=default_transport) -> None:
    """Tell Google to forget this sign-in. Best effort: failures are logged."""
    try:
        status, data = _call(transport, REVOKE_URL, {"token": tokens.refresh_token})
        if status != 200:
            log.warning("Google token revoke returned %s: %s", status, _api_message(data))
    except GoogleError as exc:
        log.warning("Could not revoke Google token: %s", exc)


# --------------------------------------------------------------------------
# Token storage
# --------------------------------------------------------------------------

_DPAPI_HEADER = b"DPAPI1\n"
_PLAIN_HEADER = b"PLAIN1\n"
_DPAPI_ENTROPY = b"VintageLensTagger/google-token"


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Encrypt/decrypt with Windows DPAPI for the current user."""
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes):
        buf = ctypes.create_string_buffer(raw, len(raw))
        return DataBlob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    func.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.POINTER(DataBlob),
                     ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    func.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    data_in, _keep1 = blob(data)
    entropy, _keep2 = blob(_DPAPI_ENTROPY)
    data_out = DataBlob()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not func(ctypes.byref(data_in), None, ctypes.byref(entropy), None, None,
                CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(data_out)):
        raise OSError(ctypes.get_last_error(), "Windows could not " + ("encrypt" if protect else "decrypt") + " the token")
    try:
        return ctypes.string_at(data_out.pbData, data_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))


def save_tokens(path: Path, tokens: Tokens) -> None:
    """Store the refresh token (not the short-lived access token)."""
    payload = json.dumps({"refresh_token": tokens.refresh_token}).encode("utf-8")
    if sys.platform == "win32":
        content = _DPAPI_HEADER + _dpapi(payload, protect=True)
    else:
        log.warning("Not on Windows: storing the Google sign-in unencrypted in %s", path)
        content = _PLAIN_HEADER + payload
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(content)
    if sys.platform != "win32":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_tokens(path: Path) -> Tokens | None:
    """The stored sign-in, or None if there isn't a usable one."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("Could not read Google sign-in %s: %s", path, exc)
        return None
    try:
        if content.startswith(_DPAPI_HEADER):
            payload = _dpapi(content[len(_DPAPI_HEADER):], protect=False)
        elif content.startswith(_PLAIN_HEADER):
            payload = content[len(_PLAIN_HEADER):]
        else:
            raise ValueError("unknown format")
        data = json.loads(payload.decode("utf-8"))
        return Tokens(refresh_token=data["refresh_token"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # e.g. copied from another Windows account, which DPAPI won't decrypt
        log.warning("Stored Google sign-in %s is unusable (%s); sign in again", path, exc)
        return None


def clear_tokens(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not delete Google sign-in %s: %s", path, exc)


# --------------------------------------------------------------------------
# Sheets
# --------------------------------------------------------------------------

@dataclass
class SheetData:
    spreadsheet_id: str
    gid: int
    title: str      # the spreadsheet's name
    tab: str        # the tab's name
    rows: list[list[str]]


class SheetsClient:
    """Signed-in access to Google Sheets. Safe to use from worker threads."""

    def __init__(self, client: ClientConfig, token_file: Path, transport=default_transport):
        self.client = client
        self.token_file = token_file
        self.transport = transport
        self._lock = threading.Lock()
        self.tokens = load_tokens(token_file)

    @property
    def signed_in(self) -> bool:
        return self.tokens is not None

    def pick_sheet(self, cancel: threading.Event | None = None, open_browser=webbrowser.open) -> str:
        """Sign in and pick a spreadsheet in the browser; blocks until done.
        Returns the spreadsheet's id. If it fails or is cancelled, an
        earlier sign-in stays as it was."""
        tokens, spreadsheet_id = pick_sheet(self.client, cancel, open_browser, self.transport,
                                            revoke_if_cancelled=not self.signed_in)
        with self._lock:  # so a failing refresh of an old sign-in can't delete the new file
            try:
                save_tokens(self.token_file, tokens)
            except OSError as exc:
                log.warning("Could not save Google sign-in: %s", exc)
            self.tokens = tokens
        log.info("Signed in to Google and picked sheet %s", spreadsheet_id)
        return spreadsheet_id

    def sign_out(self) -> None:
        with self._lock:
            tokens, self.tokens = self.tokens, None
            clear_tokens(self.token_file)
        if tokens:
            revoke(tokens, self.transport)
        log.info("Signed out of Google")

    def _forget_sign_in(self, tokens: Tokens) -> None:
        # Only if nobody signed in again meanwhile
        if self.tokens is tokens:
            self.tokens = None
            clear_tokens(self.token_file)

    def _access_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            tokens = self.tokens
            if tokens is None:
                raise SignInRequired("Not signed in to Google.")
            if force_refresh or not tokens.access_token or time.time() >= tokens.expires_at:
                try:
                    refresh_access_token(self.client, tokens, self.transport)
                except SignInRequired:
                    self._forget_sign_in(tokens)
                    raise
            return tokens.access_token

    def _get(self, url: str) -> dict:
        status, data = _call(self.transport, url, token=self._access_token())
        if status == 401:  # access token revoked or expired early: refresh once
            status, data = _call(self.transport, url, token=self._access_token(force_refresh=True))
        if status == 200:
            return data
        message = _api_message(data)
        if status == 401:
            raise SignInRequired("Google sign-in was not accepted. Sign in again.")
        if status == 403:
            if "SERVICE_DISABLED" in json.dumps(data) or "has not been used" in message:
                raise GoogleError("The Google Sheets API isn't enabled in the Google Cloud "
                                  "project (see the README).")
        if status in (403, 404):  # which one depends on why the file is out of reach
            raise GoogleError("The app can't open this sheet. It may have been deleted, or the "
                              "app's access removed. Choose it again with 'Google Sheet...'.")
        raise GoogleError(f"Google Sheets error {status}: {message or 'no details'}")

    def list_tabs(self, spreadsheet_id: str) -> tuple[str, list[tuple[int, str]]]:
        """(spreadsheet title, [(gid, tab title), ...]) in tab order."""
        fields = "properties.title,sheets.properties(sheetId,title,index)"
        url = (f"{SHEETS_API}/{urllib.parse.quote(spreadsheet_id, safe='')}"
               f"?fields={urllib.parse.quote(fields, safe='')}")
        data = self._get(url)
        sheets = sorted((s.get("properties", {}) for s in data.get("sheets", [])),
                        key=lambda p: p.get("index", 0))
        tabs = [(int(p["sheetId"]), str(p.get("title", ""))) for p in sheets if "sheetId" in p]
        return str(data.get("properties", {}).get("title", "")), tabs

    def fetch_rows(self, spreadsheet_id: str, gid: int | None) -> SheetData:
        """Cell text of one tab (the first tab if gid is None). The tab is
        found by its id, so renaming it in Google Sheets doesn't matter."""
        title, tabs = self.list_tabs(spreadsheet_id)
        if not tabs:
            raise GoogleError("The sheet has no tabs.")
        if gid is None:
            gid, tab = tabs[0]
        else:
            tab = dict(tabs).get(gid)
            if tab is None:
                raise GoogleError("The tab with the lens list was deleted from the sheet. "
                                  "Choose the sheet again with 'Google Sheet...'.")
        cell_range = "'" + tab.replace("'", "''") + "'"
        url = (f"{SHEETS_API}/{urllib.parse.quote(spreadsheet_id, safe='')}/values/"
               f"{urllib.parse.quote(cell_range, safe='')}"
               "?majorDimension=ROWS&valueRenderOption=FORMATTED_VALUE")
        data = self._get(url)
        rows = [[str(cell) for cell in row] for row in data.get("values", [])]
        return SheetData(spreadsheet_id, gid, title, tab, rows)
