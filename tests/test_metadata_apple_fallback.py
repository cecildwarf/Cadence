"""Apple Books fallback for the interactive metadata lookup.

Audnexus remains primary. Apple is consulted only after audnexus
positively reports no match: audiobook edition first, then ebook
edition for shared fields. Batch scans never use this path. All
HTTP is mocked.
"""
import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog
import metadata as meta_mod


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = ""
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise meta_mod.requests.HTTPError(f"HTTP {self.status_code}")


def _apple_audio(**overrides):
    book = {
        "collectionId": 123,
        "collectionName": "The Ember Gate (Ember Cycle, Book 3) (Unabridged)",
        "artistName": "Ann Author",
        "artworkUrl100": "https://example.test/cover/100x100bb.jpg",
        "releaseDate": "2024-05-01T07:00:00Z",
        "description": "A gate opens.<br /><br />Narrated by Nina Narrator.",
        "primaryGenreName": "Fantasy",
        "trackTimeMillis": 3600 * 1000,
    }
    book.update(overrides)
    return book


def _apple_ebook(**overrides):
    book = {
        "trackId": 456,
        "trackName": "The Ember Gate (Ember Cycle, Book 3)",
        "artistName": "Ann Author",
        "artworkUrl100": "https://example.test/ebook/100x100bb.jpg",
        "releaseDate": "2023-04-01T07:00:00Z",
        "description": "A gate opens. Narrated by Should Stay Blank.",
        "genres": ["Fantasy", "Books", "Epic Fantasy"],
        "trackTimeMillis": 3600 * 1000,
    }
    book.update(overrides)
    return book


def _fake_get(calls, *, audnexus=None, audiobook=None, ebook=None,
              audnexus_error=None):
    def fake_get(url, params=None, **kwargs):
        calls.append((url, params or {}))
        if "itunes.apple.com" in url:
            payload = audiobook if (params or {}).get("media") == "audiobook" else ebook
            return _Resp(payload or {"resultCount": 0, "results": []})
        if audnexus_error is not None:
            raise audnexus_error
        if url.endswith("/chapters"):
            return _Resp({"chapters": []})
        return _Resp(audnexus if audnexus is not None else [])
    return fake_get


def test_audnexus_no_match_falls_back_to_apple_audiobook():
    calls = []
    logs = []
    payload = {"resultCount": 1, "results": [_apple_audio()]}
    with mock.patch.object(meta_mod.requests, "get",
                           side_effect=_fake_get(calls, audiobook=payload)):
        result = meta_mod.search_with_apple_fallback(
            "The Ember Gate", "Ann Author", 3600,
            log=lambda level, msg: logs.append(msg))

    assert result["title"] == "The Ember Gate"
    assert result["author"] == "Ann Author"
    assert result["narrator"] == "Nina Narrator"
    assert result["series"] == "Ember Cycle"
    assert result["series_position"] == "3"
    assert result["genre"] == "Fantasy"
    assert result["year"] == "2024"
    assert result["description"] == "A gate opens.\n\nNarrated by Nina Narrator."
    assert result["cover_url"] == "https://example.test/cover/600x600bb.jpg"
    assert result["runtime_seconds"] == 3600
    assert result["chapters"] == []
    assert result["source"] == "apple-books"
    assert result["apple_edition"] == "audiobook"
    assert result["source_label"] == \
        "Found on Apple Books — not in Audible's catalog"
    assert [p.get("media") for u, p in calls if "itunes" in u] == ["audiobook"]
    assert any("apple-books audiobook response" in msg for msg in logs)


def test_audiobook_miss_falls_back_to_apple_ebook_shared_fields():
    calls = []
    audio_payload = {"resultCount": 1, "results": [
        _apple_audio(collectionName="A Different Book (Unabridged)")]}
    ebook_payload = {"resultCount": 1, "results": [_apple_ebook()]}
    with mock.patch.object(
            meta_mod.requests, "get",
            side_effect=_fake_get(calls, audiobook=audio_payload,
                                  ebook=ebook_payload)):
        result = meta_mod.search_with_apple_fallback(
            "The Ember Gate", "Ann Author", 3600)

    assert [p.get("media") for u, p in calls if "itunes" in u] == [
        "audiobook", "ebook"]
    assert result["title"] == "The Ember Gate"
    assert result["author"] == "Ann Author"
    assert result["series"] == "Ember Cycle"
    assert result["series_position"] == "3"
    assert result["genre"] == "Fantasy"
    assert result["genres"] == "Fantasy; Epic Fantasy"
    assert result["year"] == "2023"
    assert result["cover_url"] == "https://example.test/ebook/600x600bb.jpg"
    assert result["narrator"] == ""
    assert result["runtime_seconds"] is None
    assert result["apple_edition"] == "ebook"
    assert result["source_label"] == \
        "Found on Apple Books (ebook edition) — not in Audible's catalog"


def test_apple_ebook_without_explicit_series_leaves_series_blank():
    ebook_payload = {"resultCount": 1, "results": [
        _apple_ebook(trackName="The Ember Gate",
                     description="The third adventure begins.")]}
    with mock.patch.object(
            meta_mod.requests, "get",
            side_effect=_fake_get([], ebook=ebook_payload)):
        result = meta_mod.search_with_apple_fallback(
            "The Ember Gate", "Ann Author", 3600)
    assert result["series"] == ""
    assert result["series_position"] == ""
    assert result["genre"] == "Fantasy"


def test_audnexus_hit_never_calls_apple():
    calls = []
    audnexus = [{
        "asin": "B000000001", "title": "The Ember Gate",
        "authors": [{"name": "Ann Author"}],
        "narrators": [{"name": "Nina Narrator"}],
        "seriesPrimary": {"name": "Ember Cycle", "position": "3"},
        "releaseDate": "2024-01-01", "runtimeLengthMin": 60,
    }]
    with mock.patch.object(meta_mod.requests, "get",
                           side_effect=_fake_get(calls, audnexus=audnexus)):
        result = meta_mod.search_with_apple_fallback(
            "The Ember Gate", "Ann Author", 3600)
    assert result["source"] == "audnexus"
    assert not any("itunes" in url for url, _ in calls)


@pytest.mark.parametrize("error", [
    meta_mod.requests.ConnectionError("offline"),
    meta_mod.requests.HTTPError("HTTP 503"),
])
def test_audnexus_transport_or_http_error_never_calls_apple(error):
    calls = []
    # HTTPError is raised by raise_for_status in the real flow; a
    # transport error is raised by requests.get itself. Both must
    # bypass Apple: audnexus being down is not a no-match.
    if isinstance(error, meta_mod.requests.HTTPError):
        def fake_get(url, params=None, **kwargs):
            calls.append((url, params or {}))
            return _Resp({"error": "down"}, status=503)
    else:
        fake_get = _fake_get(calls, audnexus_error=error)
    with mock.patch.object(meta_mod.requests, "get", side_effect=fake_get):
        with pytest.raises(type(error)):
            meta_mod.search_with_apple_fallback(
                "The Ember Gate", "Ann Author", 3600)
    assert not any("itunes" in url for url, _ in calls)


def test_apple_wrong_candidates_keep_original_no_match_outcome():
    wrong_audio = {"resultCount": 1, "results": [
        _apple_audio(collectionName="Completely Elsewhere (Unabridged)")]}
    wrong_ebook = {"resultCount": 1, "results": [
        _apple_ebook(trackName="Completely Elsewhere")]}
    with mock.patch.object(
            meta_mod.requests, "get",
            side_effect=_fake_get([], audiobook=wrong_audio,
                                  ebook=wrong_ebook)):
        with pytest.raises(meta_mod.AudnexusNoMatchError,
                           match="audnexus: no match"):
            meta_mod.search_with_apple_fallback(
                "The Ember Gate", "Ann Author", 3600)


def test_apple_author_or_runtime_mismatch_is_not_confident():
    payload = {"resultCount": 2, "results": [
        _apple_audio(artistName="Bob Author"),
        _apple_audio(trackTimeMillis=7200 * 1000),
    ]}
    with mock.patch.object(meta_mod.requests, "get",
                           side_effect=_fake_get([], audiobook=payload)):
        with pytest.raises(meta_mod.AudnexusNoMatchError):
            meta_mod.search_with_apple_fallback(
                "The Ember Gate", "Ann Author", 3600)


def test_batch_lookup_never_calls_apple(monkeypatch):
    def no_match(*args, **kwargs):
        raise meta_mod.AudnexusNoMatchError("audnexus: no match")

    monkeypatch.setattr(meta_mod, "search_best", no_match)
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("batch scan must not call Apple")))
    monkeypatch.setattr(
        meta_mod, "search_with_apple_fallback",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("batch scan must not use interactive fallback")))
    assert app_mod._batch_lookup("The Ember Gate", "Ann Author", 3600) is None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH",
                        str(data_dir / "settings.json"))
    app_mod.SETTINGS.update({
        "inbox_dir": str(tmp_path / "inbox"),
        "output_dir": str(tmp_path / "out"),
        "temp_dir": str(data_dir / "temp"),
        "timezone": "UTC",
    })
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    job = {
        "id": "applejob", "status": "created",
        "folder": str(tmp_path / "inbox"),
        "files": [{"name": "book.m4b", "path": str(tmp_path / "book.m4b"),
                   "duration": 3600}],
        "metadata": {"title": "The Ember Gate", "author": "Ann Author",
                     "series": "Manual Series", "series_position": "9",
                     "chapters": [{"title": "Keep me"}]},
        "metadata_source": "manual",
    }
    app_mod.save_job(job)
    yield app_mod.app.test_client(), job
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def test_interactive_lookup_endpoint_fills_from_apple(client):
    c, job = client
    payload = {"resultCount": 1, "results": [_apple_audio()]}
    with mock.patch.object(meta_mod.requests, "get",
                           side_effect=_fake_get([], audiobook=payload)):
        resp = c.post(f"/api/jobs/{job['id']}/metadata", json={
            "title": "The Ember Gate", "author": "Ann Author"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["metadata"]["source"] == "apple-books"
    assert body["metadata"]["source_label"].startswith("Found on Apple Books")
    assert body["metadata"]["series"] == "Ember Cycle"
    assert body["metadata"]["cover_url"].endswith("/600x600bb.jpg")
    # Blank Apple chapters do not erase chapters already on the job.
    assert body["metadata"]["chapters"] == [{"title": "Keep me"}]
    saved = app_mod.load_job(job["id"])
    assert saved["metadata_source"] == "apple-books"
    assert saved["metadata"]["title"] == "The Ember Gate"


def test_interactive_lookup_no_apple_match_leaves_fields_untouched(client):
    c, job = client
    with mock.patch.object(meta_mod.requests, "get",
                           side_effect=_fake_get([])):
        resp = c.post(f"/api/jobs/{job['id']}/metadata", json={
            "title": "The Ember Gate", "author": "Ann Author"})
    assert resp.status_code == 502
    assert "audnexus: no match" in resp.get_json()["error"]
    saved = app_mod.load_job(job["id"])
    assert saved["metadata"] == job["metadata"]
    assert saved["metadata_source"] == "manual"


def test_lookup_ui_shows_apple_source_label():
    js = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "static", "app.js"),
        encoding="utf-8").read()
    assert "data.metadata.source_label" in js


def test_apple_sequel_title_is_not_a_confident_match():
    payload = {"resultCount": 1, "results": [
        _apple_audio(
            collectionName="The Ember Gate Returns (Unabridged)")]}
    with mock.patch.object(meta_mod.requests, "get",
                           side_effect=_fake_get([], audiobook=payload)):
        with pytest.raises(meta_mod.AudnexusNoMatchError):
            meta_mod.search_with_apple_fallback(
                "The Ember Gate", "Ann Author", 3600)
