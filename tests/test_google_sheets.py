"""Tests for google_sheets.py: links, the sign-in flow, token storage, and
reading sheets, with Google replaced by a fake transport."""

import base64
import hashlib
import http.client
import json
import logging
import socket
import sys
import threading
import urllib.parse
import urllib.request

import pytest

import google_sheets as gs
import lens_core as core

CLIENT = gs.ClientConfig("client-id.apps.googleusercontent.com", "client-secret")
SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


class FakeGoogle:
    """Answers the token and Sheets endpoints. `routes` maps a URL prefix
    to a list of (status, body) answers, used in order (the last repeats)."""

    def __init__(self):
        self.requests: list[urllib.request.Request] = []
        self.routes: dict[str, list[tuple[int, dict]]] = {}

    def on(self, prefix, *answers):
        self.routes[prefix] = list(answers)

    def __call__(self, request):
        self.requests.append(request)
        url = request.full_url
        for prefix in sorted(self.routes, key=len, reverse=True):
            if url.startswith(prefix):
                answers = self.routes[prefix]
                status, body = answers.pop(0) if len(answers) > 1 else answers[0]
                return status, json.dumps(body).encode()
        raise AssertionError(f"unexpected request {url}")

    def form(self, index):
        return dict(urllib.parse.parse_qsl(self.requests[index].data.decode()))


TABS = {"properties": {"title": "My Lenses"},
        "sheets": [{"properties": {"sheetId": 0, "title": "Sheet1", "index": 0}},
                   {"properties": {"sheetId": 777, "title": "Lenses", "index": 1}}]}
VALUES_PREFIX = f"{gs.SHEETS_API}/{SHEET_ID}/values/"


def signed_in_client(tmp_path, fake):
    client = gs.SheetsClient(CLIENT, tmp_path / "token.bin", transport=fake)
    client.tokens = gs.Tokens("refresh-1", "access-1", expires_at=float("inf"))
    return client


# ---- client file and link -------------------------------------------------------------

def test_sheet_url_names_the_tab():
    assert gs.sheet_url(SHEET_ID, 777) == f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit#gid=777"


def test_load_client(tmp_path):
    path = tmp_path / "google_client.json"
    assert gs.load_client(path) is None
    path.write_text(json.dumps({"installed": {"client_id": "a", "client_secret": "b"}}))
    assert gs.load_client(path) == gs.ClientConfig("a", "b")
    path.write_text(json.dumps({"web": {"client_id": "a", "client_secret": "b"}}))
    assert gs.load_client(path) is None
    path.write_text("not json")
    assert gs.load_client(path) is None


# ---- sign-in -----------------------------------------------------------

def test_pkce_challenge_is_sha256_of_verifier():
    verifier, challenge = gs.make_pkce()
    assert 43 <= len(verifier) <= 128
    digest = hashlib.sha256(verifier.encode()).digest()
    assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def test_auth_url_opens_picker_with_per_file_access():
    url = gs.build_auth_url(CLIENT, "http://127.0.0.1:5000", "st", "ch")
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert params["scope"] == "https://www.googleapis.com/auth/drive.file"  # the Picker allows no other
    assert params["trigger_onepick"] == "true" and params["prompt"] == "consent"
    assert params["mimetypes"] == "application/vnd.google-apps.spreadsheet"
    assert params["access_type"] == "offline"
    assert params["code_challenge_method"] == "S256"
    assert params["redirect_uri"] == "http://127.0.0.1:5000"
    assert params["state"] == "st"


def browser_that_redirects(*extra_first, picked=SHEET_ID):
    """An open_browser stand-in that hits the redirect URL the way Google
    would, after sending any `extra_first` (query dicts) first."""
    seen = {}

    def open_browser(url):
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        seen.update(params)

        def go():
            for query in extra_first:
                try:
                    urllib.request.urlopen(f"{params['redirect_uri']}/?{urllib.parse.urlencode(query)}")
                except urllib.error.HTTPError:
                    pass
            urllib.request.urlopen(
                f"{params['redirect_uri']}/?code=the-code&state={params['state']}"
                + (f"&picked_file_ids={picked}" if picked else "")).read()
        threading.Thread(target=go, daemon=True).start()
        return True

    return open_browser, seen


def test_pick_exchanges_code_with_pkce_verifier():
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}))
    open_browser, seen = browser_that_redirects()
    tokens, spreadsheet_id = gs.pick_sheet(CLIENT, open_browser=open_browser, transport=fake, timeout=10)
    assert (tokens.refresh_token, tokens.access_token, spreadsheet_id) == ("ref", "acc", SHEET_ID)
    form = fake.form(0)
    assert form["code"] == "the-code"
    assert form["grant_type"] == "authorization_code"
    assert form["redirect_uri"] == seen["redirect_uri"]
    digest = hashlib.sha256(form["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == seen["code_challenge"]


def test_pick_ignores_redirects_with_wrong_state():
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}))
    open_browser, _ = browser_that_redirects({"code": "forged", "state": "wrong"}, {})
    tokens, spreadsheet_id = gs.pick_sheet(CLIENT, open_browser=open_browser, transport=fake, timeout=10)
    assert (tokens.refresh_token, spreadsheet_id) == ("ref", SHEET_ID)
    assert fake.form(0)["code"] == "the-code"


def test_pick_can_be_cancelled():
    cancel = threading.Event()

    def open_browser(_url):
        cancel.set()  # the user gives up straight away
        return True

    with pytest.raises(gs.SignInCancelled):
        gs.pick_sheet(CLIENT, cancel, open_browser=open_browser, transport=FakeGoogle(), timeout=10)


def test_pick_denied_in_browser():
    def open_browser(url):
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        threading.Thread(target=lambda: urllib.request.urlopen(
            f"{params['redirect_uri']}/?error=access_denied&state={params['state']}").read(),
            daemon=True).start()
        return True

    with pytest.raises(gs.SignInCancelled):
        gs.pick_sheet(CLIENT, open_browser=open_browser, transport=FakeGoogle(), timeout=10)


def test_pick_survives_silent_browser_connection():
    """Browsers open spare connections without sending anything on them."""
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}))
    redirect, _ = browser_that_redirects()
    spare = []

    def open_browser(url):
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        port = urllib.parse.urlsplit(params["redirect_uri"]).port
        spare.append(socket.create_connection(("127.0.0.1", port)))
        return redirect(url)

    result = []
    # In a thread, so that a hang fails the test instead of blocking the run
    worker = threading.Thread(target=lambda: result.append(
        gs.pick_sheet(CLIENT, open_browser=open_browser, transport=fake, timeout=5)), daemon=True)
    worker.start()
    worker.join(8)
    for sock in spare:
        sock.close()
    assert result and result[0][1] == SHEET_ID


def test_pick_does_not_log_the_code(caplog):
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}))
    open_browser, _ = browser_that_redirects()
    with caplog.at_level(logging.DEBUG, logger="cr3_lens_tagger"):
        gs.pick_sheet(CLIENT, open_browser=open_browser, transport=fake, timeout=10)
    assert "redirect server" in caplog.text
    assert "the-code" not in caplog.text


def test_pick_without_choosing_a_file():
    open_browser, _ = browser_that_redirects(picked=None)
    # FakeGoogle has no routes: the code must not be exchanged
    with pytest.raises(gs.SignInCancelled, match="No sheet was chosen"):
        gs.pick_sheet(CLIENT, open_browser=open_browser, transport=FakeGoogle(), timeout=10)


def test_client_pick_stores_sign_in(tmp_path):
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}))
    client = gs.SheetsClient(CLIENT, tmp_path / "token.bin", transport=fake)
    open_browser, _ = browser_that_redirects()
    assert client.pick_sheet(open_browser=open_browser) == SHEET_ID
    assert client.signed_in
    assert gs.load_tokens(client.token_file).refresh_token == "ref"


def test_cancelled_repick_keeps_earlier_sign_in(tmp_path):
    """Revoking the unused token would cancel the earlier sign-in too."""
    cancel = threading.Event()
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}))
    client = signed_in_client(tmp_path, fake)

    def transport(request):
        cancel.set()
        return fake(request)

    client.transport = transport
    open_browser, _ = browser_that_redirects()
    with pytest.raises(gs.SignInCancelled):
        client.pick_sheet(cancel, open_browser)
    assert client.tokens.refresh_token == "refresh-1"
    assert [r.full_url for r in fake.requests] == [gs.TOKEN_URL]


def test_cancel_during_code_exchange_stays_signed_out(tmp_path):
    cancel = threading.Event()
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}))
    fake.on(gs.REVOKE_URL, (200, {}))

    def transport(request):
        cancel.set()
        return fake(request)

    client = gs.SheetsClient(CLIENT, tmp_path / "token.bin", transport=transport)
    open_browser, _ = browser_that_redirects()
    with pytest.raises(gs.SignInCancelled):
        client.pick_sheet(cancel, open_browser)
    assert not client.signed_in and not client.token_file.exists()
    assert fake.form(1)["token"] == "ref"  # revoked


# ---- token storage -----------------------------------------------------

def test_tokens_round_trip_without_access_token(tmp_path):
    path = tmp_path / "token.bin"
    gs.save_tokens(path, gs.Tokens("refresh-secret", "access", 123.0))
    if sys.platform == "win32":
        assert b"refresh-secret" not in path.read_bytes()  # encrypted with DPAPI
    loaded = gs.load_tokens(path)
    assert (loaded.refresh_token, loaded.access_token) == ("refresh-secret", "")


def test_unreadable_token_file_means_signed_out(tmp_path):
    path = tmp_path / "token.bin"
    assert gs.load_tokens(path) is None
    path.write_bytes(b"DPAPI1\nnot really encrypted")
    assert gs.load_tokens(path) is None


# ---- reading sheets ----------------------------------------------------

def test_fetch_rows_finds_tab_by_id_and_quotes_its_name(tmp_path):
    fake = FakeGoogle()
    renamed = json.loads(json.dumps(TABS))
    renamed["sheets"][1]["properties"]["title"] = "Bob's lenses"
    fake.on(f"{gs.SHEETS_API}/{SHEET_ID}?", (200, renamed))
    fake.on(VALUES_PREFIX, (200, {"values": [["Maker", "Model", "Focal", "Aperture"],
                                             ["Helios", "44-2", "58mm", "f2"], ["Pentax"]]}))
    sheet = signed_in_client(tmp_path, fake).fetch_rows(SHEET_ID, 777)
    assert (sheet.title, sheet.tab, sheet.gid) == ("My Lenses", "Bob's lenses", 777)
    assert sheet.rows[1] == ["Helios", "44-2", "58mm", "f2"]
    values_url = fake.requests[-1].full_url
    assert urllib.parse.unquote(values_url[len(VALUES_PREFIX):].split("?")[0]) == "'Bob''s lenses'"
    assert fake.requests[-1].headers["Authorization"] == "Bearer access-1"


def test_fetch_rows_without_gid_uses_first_tab(tmp_path):
    fake = FakeGoogle()
    fake.on(f"{gs.SHEETS_API}/{SHEET_ID}?", (200, TABS))
    fake.on(VALUES_PREFIX, (200, {}))  # an empty tab has no "values"
    sheet = signed_in_client(tmp_path, fake).fetch_rows(SHEET_ID, None)
    assert (sheet.gid, sheet.tab, sheet.rows) == (0, "Sheet1", [])


def test_deleted_tab_is_reported(tmp_path):
    fake = FakeGoogle()
    fake.on(f"{gs.SHEETS_API}/{SHEET_ID}?", (200, TABS))
    with pytest.raises(gs.GoogleError, match="deleted"):
        signed_in_client(tmp_path, fake).fetch_rows(SHEET_ID, 999)


def test_expired_access_token_is_refreshed_once(tmp_path):
    fake = FakeGoogle()
    fake.on(f"{gs.SHEETS_API}/{SHEET_ID}?", (401, {"error": {"status": "UNAUTHENTICATED"}}), (200, TABS))
    fake.on(gs.TOKEN_URL, (200, {"access_token": "access-2", "expires_in": 3600}))
    client = signed_in_client(tmp_path, fake)
    title, tabs = client.list_tabs(SHEET_ID)
    assert title == "My Lenses" and tabs == [(0, "Sheet1"), (777, "Lenses")]
    assert fake.form(1)["grant_type"] == "refresh_token"
    assert fake.form(1)["refresh_token"] == "refresh-1"
    assert fake.requests[-1].headers["Authorization"] == "Bearer access-2"


def test_revoked_sign_in_forgets_stored_token(tmp_path):
    fake = FakeGoogle()
    fake.on(gs.TOKEN_URL, (400, {"error": "invalid_grant"}))
    client = signed_in_client(tmp_path, fake)
    gs.save_tokens(client.token_file, client.tokens)
    client.tokens.expires_at = 0  # needs a refresh
    with pytest.raises(gs.SignInRequired):
        client.list_tabs(SHEET_ID)
    assert not client.signed_in
    assert not client.token_file.exists()


def test_not_signed_in(tmp_path):
    client = gs.SheetsClient(CLIENT, tmp_path / "token.bin", transport=FakeGoogle())
    assert not client.signed_in
    with pytest.raises(gs.SignInRequired):
        client.list_tabs(SHEET_ID)


@pytest.mark.parametrize("status, body, match", [
    (403, {"error": {"message": "The caller does not have permission"}}, "can't open this sheet"),
    (403, {"error": {"message": "Google Sheets API has not been used in project 1 before",
                     "details": [{"reason": "SERVICE_DISABLED"}]}}, "isn't enabled"),
    (404, {"error": {"message": "Requested entity was not found."}}, "can't open this sheet"),
    (500, {"error": {"message": "Internal error"}}, "500: Internal error"),
])
def test_api_errors_have_clear_messages(tmp_path, status, body, match):
    fake = FakeGoogle()
    fake.on(f"{gs.SHEETS_API}/{SHEET_ID}?", (status, body))
    with pytest.raises(gs.GoogleError, match=match):
        signed_in_client(tmp_path, fake).list_tabs(SHEET_ID)


def test_network_failure_is_offline(monkeypatch):
    def refuse(*_args, **_kw):
        raise urllib.error.URLError("no route to host")
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(gs.Offline, match="no route to host"):
        gs.default_transport(urllib.request.Request(gs.TOKEN_URL))


def test_connection_dropped_mid_answer_is_offline(monkeypatch):
    def drop(*_args, **_kw):
        raise http.client.IncompleteRead(b"{")
    monkeypatch.setattr(urllib.request, "urlopen", drop)
    with pytest.raises(gs.Offline):
        gs.default_transport(urllib.request.Request(gs.TOKEN_URL))


def test_sign_out_revokes_and_deletes(tmp_path):
    fake = FakeGoogle()
    fake.on(gs.REVOKE_URL, (200, {}))
    client = signed_in_client(tmp_path, fake)
    gs.save_tokens(client.token_file, client.tokens)
    client.sign_out()
    assert not client.signed_in and not client.token_file.exists()
    assert fake.form(0)["token"] == "refresh-1"


# ---- sheet rows -> lenses ----------------------------------------------

def test_sheet_rows_parse_like_csv():
    text = "Maker,Model,Focal Length,Aperture,Mount\nHelios,44-2,58mm,1:2,M42\nPentax,Super-Takumar,28mm\n"
    rows = [["Maker", "Model", "Focal Length", "Aperture", "Mount"],
            ["Helios", "44-2", "58mm", "1:2", "M42"],
            ["Pentax", "Super-Takumar", "28mm"]]  # Sheets drops trailing empty cells
    assert core.parse_lens_rows(rows) == core.parse_lens_csv(text)


def test_sheet_cache_only_matches_same_sheet_and_tab(tmp_path):
    path = tmp_path / "cache.json"
    core.write_sheet_cache(path, SHEET_ID, 777, "My Lenses › Lenses", [["Helios", "44-2", "58mm"]])
    cache = core.load_sheet_cache(path, SHEET_ID, 777)
    assert cache["rows"] == [["Helios", "44-2", "58mm"]] and cache["name"] == "My Lenses › Lenses"
    assert core.load_sheet_cache(path, SHEET_ID, 0) is None
    assert core.load_sheet_cache(path, "other", 777) is None
    assert core.load_sheet_cache(tmp_path / "missing.json", SHEET_ID, 777) is None
