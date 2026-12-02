"""audnexus metadata lookup tests.

Verified live 2026-12-02 against the real API:
- Live host is https://api.audnex.us — the old api.audnexus.com
  returns empty replies, and its /books?title= search route 404s.
- Search is GET /books/search?q=<title author>, returning a list;
  "Fyre Angie Sage" returns exactly the Fyre record.
- The Fyre book record (ASIN B00BW9HUF6) carries
  runtimeLengthMin 904, releaseDate 2013-04-16, series null and
  no chapters — so series/chapters stay manual for that book.
- No API key, account or auth header on any endpoint used here.

All HTTP here is mocked: unit tests must not touch the network.
"""
import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import metadata as meta_mod

# Shape of the live /books/B00BW9HUF6 response, trimmed.
FYRE_BOOK = {
    "asin": "B00BW9HUF6",
    "title": "Septimus Heap, Book Seven: Fyre",
    "authors": [{"name": "Angie Sage"}],
    "narrators": [{"name": "Gerard Doyle"}],
    "series": None,
    # Live record: series is null, seriesPrimary carries it.
    "seriesPrimary": {"asin": "B0073X2974", "name": "Septimus Heap",
                      "position": "7"},
    "genres": [{"name": "Children's Fantasy"}],
    "releaseDate": "2013-04-16T00:00:00.000Z",
    "description": "The seventh book in the Septimus Heap series.",
    "image": "https://m.media-amazon.com/images/I/A19sagpwnjL.jpg",
    "runtimeLengthMin": 904,
    "chapters": [],
}


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise meta_mod.requests.HTTPError(f"HTTP {self.status_code}")


def test_default_api_url_is_the_live_host():
    assert meta_mod.DEFAULT_API_URL == "https://api.audnex.us"
    assert app_mod.DEFAULTS["audnexus_url"] == "https://api.audnex.us"


def test_fetch_by_asin_hits_live_host_and_normalises():
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp(dict(FYRE_BOOK))) as get:
        result = meta_mod.fetch_by_asin("B00BW9HUF6")
    # First call fetches the book; a second call fills in chapters.
    assert get.call_args_list[0].args[0] == \
        "https://api.audnex.us/books/B00BW9HUF6"
    assert result["author"] == "Angie Sage"
    assert result["narrator"] == "Gerard Doyle"
    assert result["year"] == "2013"
    assert result["runtime_seconds"] == 904 * 60  # 15h 04m
    # series is null in the record, but seriesPrimary carries it.
    assert result["series"] == "Septimus Heap"
    assert result["series_position"] == "7"
    assert result["asin"] == "B00BW9HUF6"


def test_series_falls_back_to_series_primary():
    book = {"title": "Septimus Heap, Book Two: Flyte", "series": None,
            "seriesPrimary": {"name": "Septimus Heap", "position": "2"}}
    result = meta_mod.normalise(book)
    assert result["series"] == "Septimus Heap"
    assert result["series_position"] == "2"


def test_fetch_by_asin_pulls_chapters_from_chapters_endpoint():
    book = dict(FYRE_BOOK)
    book["chapters"] = []
    chapters_payload = {"asin": "B00BW9HUF6", "chapters": [
        {"title": "Prologue: Harbinger", "startOffsetSec": 27,
         "lengthMs": 1235999},
        {"title": "1: What Lies Beneath", "startOffsetSec": 1263,
         "lengthMs": 1179249},
    ]}

    def fake_get(url, **kw):
        if url.endswith("/chapters"):
            return _Resp(chapters_payload)
        return _Resp(book)

    with mock.patch.object(meta_mod.requests, "get",
                           side_effect=fake_get) as get:
        result = meta_mod.fetch_by_asin("B00BW9HUF6")
    assert [u.args[0] for u in get.call_args_list] == [
        "https://api.audnex.us/books/B00BW9HUF6",
        "https://api.audnex.us/books/B00BW9HUF6/chapters"]
    assert [c["title"] for c in result["chapters"]] == [
        "Prologue: Harbinger", "1: What Lies Beneath"]
    assert result["chapters"][0]["start_sec"] == 27


def test_chapters_endpoint_failure_leaves_chapters_empty():
    book = dict(FYRE_BOOK)
    book["chapters"] = []

    def fake_get(url, **kw):
        if url.endswith("/chapters"):
            return _Resp({"error": "Not Found"}, status=404)
        return _Resp(book)

    with mock.patch.object(meta_mod.requests, "get", side_effect=fake_get):
        result = meta_mod.fetch_by_asin("B00BW9HUF6")
    assert result["chapters"] == []


def test_search_uses_books_search_route_with_combined_query():
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp([dict(FYRE_BOOK)])) as get:
        result = meta_mod.search("Fyre", "Angie Sage")
    first = get.call_args_list[0]
    assert first.args[0] == "https://api.audnex.us/books/search"
    assert first.kwargs["params"] == {"q": "Fyre Angie Sage"}
    assert result["asin"] == "B00BW9HUF6"


def test_search_empty_list_raises_no_match():
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp([])):
        try:
            meta_mod.search("No Such Book")
        except ValueError as exc:
            assert "no match" in str(exc)
        else:
            raise AssertionError("search should have raised ValueError")


def test_load_settings_migrates_dead_audnexus_host(tmp_path, monkeypatch):
    saved = {"audnexus_url": "https://api.audnexus.com",
             "timezone": "UTC"}
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(saved))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(settings_path))
    loaded = app_mod.load_settings()
    assert loaded["audnexus_url"] == "https://api.audnex.us"


def test_load_settings_keeps_a_custom_audnexus_url(tmp_path, monkeypatch):
    saved = {"audnexus_url": "http://192.168.68.66:3000",
             "timezone": "UTC"}
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(saved))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(settings_path))
    assert app_mod.load_settings()["audnexus_url"] == "http://192.168.68.66:3000"
