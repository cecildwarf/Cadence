"""Plex collections tests — against a local mock Plex server.

Cadence cannot reach the real Plex from this VM (the hop to
Juggernaut returns 401), so the request shapes the batch tab
sends to Plex are verified here against a tiny local HTTP
server that records every request (method, path, query params,
X-Plex-Token header) and answers with canned Plex XML. Live
verification on the Beelink is the final proof.

Standing scope rule: collections are created in the audiobook
library section ONLY (type 'artist') — never in a movie or TV
section. These tests assert exactly that.
"""
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import batch_update as batch_mod
import cadence_logging as flog
import plex_collections as plex_coll

TOKEN = "test-token-123"
MACHINE = "MACHINE123"
OUT_DIR = "/disks/Audiobooks"

SERIES = [{"series": "Horus Heresy", "books": [
    {"title": "Horus Rising", "author": "Dan Abnett", "position": "1",
     "rel_path": "Dan Abnett/Horus Heresy/2013 - Horus Rising "
                 "[Horus Heresy 1]/Horus Rising.m4b"},
    {"title": "False Gods", "author": "Dan Abnett", "position": "2",
     "rel_path": "Dan Abnett/Horus Heresy/2013 - False Gods "
                 "[Horus Heresy 2]/False Gods.m4b"},
]}]

ALBUMS = [
    ("101", "Horus Rising",
     "/disks/Audiobooks/Dan Abnett/Horus Heresy/2013 - Horus Rising "
     "[Horus Heresy 1]/Horus Rising.m4b"),
    ("102", "False Gods",
     "/disks/Audiobooks/Dan Abnett/Horus Heresy/2013 - False Gods "
     "[Horus Heresy 2]/False Gods.m4b"),
]


def _xml_escape(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


class MockPlex:
    """Canned Plex + a log of every request it saw."""

    def __init__(self):
        self.requests = []
        self.sections = [
            ("1", "movie", "Movies", ["/disks/Movies"]),
            ("2", "show", "TV Shows", ["/disks/TV"]),
            ("3", "artist", "Audiobooks", ["/disks/Audiobooks"]),
        ]
        self.albums = {"3": list(ALBUMS)}
        self.collections = []  # {ratingKey, title, subtype, smart, items}
        self.next_collection_id = 900

    # -- canned responses -------------------------------------------
    def sections_xml(self):
        dirs = "".join(
            f'<Directory key="{k}" type="{t}" title="{title}">'
            + "".join(f'<Location path="{_xml_escape(p)}"/>'
                      for p in locs)
            + "</Directory>"
            for k, t, title, locs in self.sections)
        return f"<MediaContainer size=\"{len(self.sections)}\">{dirs}</MediaContainer>"

    def albums_xml(self, section_id):
        albums = self.albums.get(section_id, [])
        dirs = "".join(
            f'<Directory ratingKey="{k}" type="album" '
            f'title="{_xml_escape(title)}"><Media><Part file="{_xml_escape(f)}"/>'
            "</Media></Directory>"
            for k, title, f in albums)
        return f"<MediaContainer size=\"{len(albums)}\">{dirs}</MediaContainer>"

    def collections_xml(self, section_id):
        dirs = "".join(
            f'<Directory ratingKey="{c["ratingKey"]}" type="collection" '
            f'title="{_xml_escape(c["title"])}" subtype="{c["subtype"]}" '
            f'smart="{"1" if c["smart"] else "0"}"/>'
            for c in self.collections)
        return f"<MediaContainer size=\"{len(self.collections)}\">{dirs}</MediaContainer>"

    def items_xml(self, collection_id):
        coll = next((c for c in self.collections
                     if c["ratingKey"] == collection_id), None)
        items = coll["items"] if coll else []
        titles = {k: t for k, t, _f in ALBUMS}
        dirs = "".join(
            f'<Directory ratingKey="{k}" type="album" '
            f'title="{_xml_escape(titles.get(k, "?"))}"/>'
            for k in items)
        return f"<MediaContainer size=\"{len(items)}\">{dirs}</MediaContainer>"

    # -- request handling -------------------------------------------
    def handle(self, handler, method):
        parsed = urlparse(handler.path)
        query = parse_qs(parsed.query)
        self.requests.append({
            "method": method, "path": parsed.path, "query": query,
            "headers": {k.lower(): v for k, v in handler.headers.items()},
        })
        path = parsed.path
        body, status = "<MediaContainer/>", 200
        match = re.match(r"^/library/sections/(\d+)/all$", path)
        if method == "GET" and path == "/":
            body = (f'<MediaContainer machineIdentifier="{MACHINE}">'
                    "</MediaContainer>")
        elif method == "GET" and path == "/library/sections":
            body = self.sections_xml()
        elif method == "GET" and match:
            body = self.albums_xml(match.group(1))
        elif method == "GET" and re.match(
                r"^/library/sections/(\d+)/collections$", path):
            body = self.collections_xml(path.split("/")[3])
        elif method == "GET" and re.match(
                r"^/library/collections/(\d+)/items$", path):
            body = self.items_xml(path.split("/")[3])
        elif method == "POST" and path == "/library/collections":
            uri = query.get("uri", [""])[0]
            keys = uri.rsplit("/metadata/", 1)[-1].split(",") \
                if "/metadata/" in uri else []
            new_id = str(self.next_collection_id)
            self.next_collection_id += 1
            self.collections.append({
                "ratingKey": new_id,
                "title": query.get("title", [""])[0],
                "subtype": "album", "smart": False,
                "items": [k for k in keys if k],
            })
            body = (f'<MediaContainer><Directory ratingKey="{new_id}" '
                    f'type="collection" title="{_xml_escape(query.get("title", [""])[0])}"/>'
                    "</MediaContainer>")
        elif method == "PUT" and re.match(
                r"^/library/collections/(\d+)/items$", path):
            coll_id = path.split("/")[3]
            uri = query.get("uri", [""])[0]
            keys = uri.rsplit("/metadata/", 1)[-1].split(",") \
                if "/metadata/" in uri else []
            coll = next((c for c in self.collections
                         if c["ratingKey"] == coll_id), None)
            if coll is not None:
                for key in keys:
                    if key and key not in coll["items"]:
                        coll["items"].append(key)
        elif method == "PUT" and re.match(
                r"^/library/collections/(\d+)/items/(\d+)/move$", path):
            parts = path.split("/")
            coll_id, item = parts[3], parts[5]
            after = query.get("after", [None])[0]
            coll = next((c for c in self.collections
                         if c["ratingKey"] == coll_id), None)
            if coll is not None and item in coll["items"]:
                coll["items"].remove(item)
                if after and after in coll["items"]:
                    coll["items"].insert(coll["items"].index(after) + 1,
                                        item)
                else:
                    coll["items"].insert(0, item)
        elif method == "PUT" and re.match(r"^/library/metadata/\d+$", path):
            pass  # collectionSort edit — recorded, no state needed
        else:
            status = 404
            body = "<MediaContainer/>"
        handler.send_response(status)
        handler.send_header("Content-Type", "application/xml")
        handler.send_header("Content-Length", str(len(body.encode())))
        handler.end_headers()
        handler.wfile.write(body.encode())

    def calls(self, method=None, path=None):
        return [r for r in self.requests
                if (method is None or r["method"] == method)
                and (path is None or r["path"] == path)]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.mock.handle(self, "GET")

    def do_POST(self):
        self.server.mock.handle(self, "POST")

    def do_PUT(self):
        self.server.mock.handle(self, "PUT")


@pytest.fixture()
def mock_plex():
    mock = MockPlex()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.mock = mock
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield mock, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def _freeze_runner():
    app_mod.QUEUE_RUNNER_ENABLED = False
    yield
    app_mod.QUEUE_RUNNER_ENABLED = True


@pytest.fixture()
def client(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    inbox = tmp_path / "inbox"
    out = tmp_path / "out"
    inbox.mkdir(parents=True)
    out.mkdir(parents=True)
    (data_dir / "temp").mkdir(parents=True)
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(data_dir / "settings.json"))
    app_mod.SETTINGS.update({
        "inbox_dir": str(inbox), "output_dir": str(out),
        "processed_dir": "", "review_dir": "",
        "temp_dir": str(data_dir / "temp"), "timezone": "UTC",
    })
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    yield app_mod.app.test_client(), tmp_path
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def _uri_keys(request):
    """The rating keys carried by one request's uri param."""
    uri = request["query"].get("uri", [""])[0]
    if "/metadata/" not in uri:
        return []
    return [k for k in uri.rsplit("/metadata/", 1)[-1].split(",") if k]


# --- Create ---------------------------------------------------------------

def test_create_collection_for_new_series(mock_plex):
    mock, base = mock_plex
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    assert result["ok"] is True
    assert result["section"] == {"key": "3", "title": "Audiobooks"}
    assert len(result["results"]) == 1
    row = result["results"][0]
    assert row["status"] == "created"
    assert row["added"] == 2
    assert row["total"] == 2
    assert row["missing"] == []
    # Every request carried the token.
    assert mock.requests
    assert all(r["headers"].get("x-plex-token") == TOKEN
               for r in mock.requests)
    # The albums were read from the AUDIOBOOK section only.
    all_calls = mock.calls("GET", "/library/sections/3/all")
    assert len(all_calls) == 1
    assert all_calls[0]["query"].get("type") == ["9"]
    # The create call: POST, audiobook section, album type, the
    # series name, not smart, both books in reading order.
    creates = mock.calls("POST", "/library/collections")
    assert len(creates) == 1
    q = creates[0]["query"]
    assert q.get("sectionId") == ["3"]
    assert q.get("type") == ["9"]
    assert q.get("title") == ["Horus Heresy"]
    assert q.get("smart") == ["0"]
    assert _uri_keys(creates[0]) == ["101", "102"]
    # The collection is set to custom sort (reading order).
    sorts = mock.calls("PUT", "/library/metadata/900")
    assert len(sorts) == 1
    assert sorts[0]["query"].get("collectionSort.value") == ["2"]
    assert sorts[0]["query"].get("collectionSort.locked") == ["1"]
    # No request ever touched the movie or TV sections.
    assert not mock.calls("GET", "/library/sections/1/all")
    assert not mock.calls("GET", "/library/sections/2/all")
    assert not any(r["query"].get("sectionId") in (["1"], ["2"])
                   for r in mock.requests)


def test_create_never_targets_movie_or_tv_section(mock_plex):
    # The scope rule, stated plainly: even with movie + TV
    # sections present, every collection call targets the
    # 'artist' section and no other.
    mock, base = mock_plex
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    assert result["ok"] is True
    for r in mock.requests:
        assert "/library/sections/1/" not in r["path"]
        assert "/library/sections/2/" not in r["path"]
        assert r["query"].get("sectionId") not in (["1"], ["2"])
    assert mock.calls("POST", "/library/collections")[0]["query"].get(
        "sectionId") == ["3"]


# --- Update -----------------------------------------------------------------

def test_update_existing_collection_adds_missing_only(mock_plex):
    mock, base = mock_plex
    mock.collections.append({"ratingKey": "900", "title": "Horus Heresy",
                             "subtype": "album", "smart": False,
                             "items": ["101"]})
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    row = result["results"][0]
    assert row["status"] == "updated"
    assert row["added"] == 1
    # Only the missing book was added — the one already in the
    # collection was never added twice.
    adds = mock.calls("PUT", "/library/collections/900/items")
    assert len(adds) == 1
    assert _uri_keys(adds[0]) == ["102"]
    assert not mock.calls("POST", "/library/collections")
    # The collection now holds both books, in reading order.
    assert mock.collections[0]["items"] == ["101", "102"]


def test_order_enforced_with_move(mock_plex):
    mock, base = mock_plex
    mock.collections.append({"ratingKey": "900", "title": "Horus Heresy",
                             "subtype": "album", "smart": False,
                             "items": ["102", "101"]})
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    row = result["results"][0]
    assert row["status"] == "updated"
    assert row["added"] == 0
    assert row["moves"] == 1
    # Nothing was added (both books were already there); the
    # out-of-order book was moved to the front of the collection.
    assert not mock.calls("PUT", "/library/collections/900/items")
    moves = mock.calls("PUT", "/library/collections/900/items/101/move")
    assert len(moves) == 1
    assert "after" not in moves[0]["query"]  # to the front
    assert mock.collections[0]["items"] == ["101", "102"]


def test_already_complete_collection_is_skipped(mock_plex):
    mock, base = mock_plex
    mock.collections.append({"ratingKey": "900", "title": "Horus Heresy",
                             "subtype": "album", "smart": False,
                             "items": ["101", "102"]})
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    row = result["results"][0]
    assert row["status"] == "skipped"
    assert "Already complete" in row["reason"]
    assert not mock.calls("PUT", "/library/collections/900/items")


# --- Skips and failures ------------------------------------------------------

def test_single_book_series_skipped(mock_plex):
    mock, base = mock_plex
    single = [{"series": "Horus Heresy", "books": SERIES[0]["books"][:1]}]
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, single)
    assert result["ok"] is True
    row = result["results"][0]
    assert row["status"] == "skipped"
    assert "one-book" in row["reason"]
    assert not mock.calls("POST", "/library/collections")


def test_book_not_in_plex_reported(mock_plex):
    mock, base = mock_plex
    mock.albums = {"3": [ALBUMS[0]]}  # only Horus Rising is in Plex
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    row = result["results"][0]
    assert row["status"] == "skipped"
    assert row["missing"] == ["False Gods"]
    assert "not in Plex yet" in row["reason"]
    assert not mock.calls("POST", "/library/collections")


def test_section_ambiguity_fails_plainly(mock_plex):
    mock, base = mock_plex
    mock.sections = [
        ("3", "artist", "Audiobooks", ["/disks/Audiobooks"]),
        ("4", "artist", "Music", ["/disks/Music"]),
    ]
    result = plex_coll.build_collections(base, TOKEN, "/disks/Other",
                                         SERIES)
    assert result["ok"] is False
    assert "audiobook section" in result["error"].lower()
    assert not mock.calls("POST", "/library/collections")


def test_no_audiobook_section_fails_plainly(mock_plex):
    mock, base = mock_plex
    mock.sections = [
        ("1", "movie", "Movies", ["/disks/Movies"]),
        ("2", "show", "TV Shows", ["/disks/TV"]),
    ]
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    assert result["ok"] is False
    assert "No audiobook section" in result["error"]
    assert not mock.calls("POST", "/library/collections")


def test_plex_not_configured(mock_plex):
    mock, base = mock_plex
    result = plex_coll.build_collections("", "", OUT_DIR, SERIES)
    assert result["ok"] is False
    assert "Settings" in result["error"]
    assert mock.requests == []


def test_plex_request_failure_reported_per_series(mock_plex):
    mock, base = mock_plex
    mock.albums = {"3": list(ALBUMS)}
    # Break the collections list: Plex answers 404 for it, so the
    # whole run fails plainly before anything is created.
    original = mock.handle
    def broken(handler, method):
        if handler.path.startswith("/library/sections/3/collections"):
            handler.send_response(404)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            mock.requests.append({"method": method,
                                  "path": "/library/sections/3/collections",
                                  "query": {}, "headers": {}})
            return
        return original(handler, method)
    mock.handle = broken
    result = plex_coll.build_collections(base, TOKEN, OUT_DIR, SERIES)
    assert result["ok"] is False
    assert result["error"]
    assert not mock.calls("POST", "/library/collections")


# --- Endpoint wiring ----------------------------------------------------------

def test_endpoint_requires_plex_configured(client):
    c, tmp_path = client
    res = c.post("/api/batch-update/collections",
                 json={"series_list": SERIES})
    assert res.status_code == 400
    assert "Settings" in res.get_json()["error"]


def test_endpoint_builds_collections_with_mock(client, mock_plex,
                                               monkeypatch):
    mock, base = mock_plex
    c, tmp_path = client
    out = tmp_path / "out"
    # The mock Plex reports the books under the test output dir,
    # so the endpoint's file-path match works.
    mock.albums = {"3": [
        (key, title, str(out / book["rel_path"]))
        for (key, title, _f), book in zip(ALBUMS, SERIES[0]["books"])]}
    monkeypatch.setitem(app_mod.SETTINGS, "plex_url", base)
    monkeypatch.setitem(app_mod.SETTINGS, "plex_token", TOKEN)
    res = c.post("/api/batch-update/collections",
                 json={"series_list": SERIES})
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["section"] == {"key": "3", "title": "Audiobooks"}
    assert len(data["results"]) == 1
    assert data["results"][0]["status"] == "created"
    assert mock.calls("POST", "/library/collections")[0]["query"].get(
        "sectionId") == ["3"]
