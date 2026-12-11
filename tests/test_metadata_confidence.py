"""ASIN re-search, queue-time lookup chain, and confidence checks.

Three linked behaviours:
  * interactive Look up: title search -> Audible ID embedded in
    the title/filename -> Apple Books;
  * a book that jumps straight to the queue runs the same
    searches (ASIN -> title -> Apple) during validation;
  * a lookup record that disagrees with the file's own tags
    (author, series, radically different title) routes to manual
    review instead of being silently applied, and the build-time
    stage never overwrites identity fields with an unchecked
    record. All HTTP is mocked.
"""
import os
import subprocess
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog
import metadata as meta_mod
import single_file as single_mod


def _tone(path: str, seconds: int = 2) -> None:
    codec = "aac" if str(path).endswith(".m4b") else "libmp3lame"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", codec, "-b:a", "128k", str(path)],
                   check=True, timeout=120)


def _tag_mp3(path, title="The Tagged Book", author="Ann Author",
             narrator="Nina Narrator", grouping=None, series=None):
    from mutagen.id3 import ID3, TIT1, TIT2, TPE1, TPE2, TXXX
    tags = ID3()
    tags.add(TIT2(encoding=3, text=title))
    tags.add(TPE1(encoding=3, text=narrator))
    tags.add(TPE2(encoding=3, text=author))
    if grouping:
        tags.add(TIT1(encoding=3, text=grouping))
    if series:
        name, position = series
        tags.add(TXXX(encoding=3, desc="SERIES", text=name))
        tags.add(TXXX(encoding=3, desc="SERIES-PART", text=position))
    tags.save(str(path))


def _tag_m4b(path, title="The Tagged Book", author="Ann Author",
             narrator="Nina Narrator", grouping=None, series=None):
    from mutagen.mp4 import MP4
    audio = MP4(str(path))
    audio["\xa9nam"] = [title]
    audio["aART"] = [author]
    audio["\xa9ART"] = [narrator]
    if grouping:
        audio["\xa9grp"] = [grouping]
    if series:
        name, position = series
        audio["----:com.apple.iTunes:SERIES"] = [name.encode()]
        audio["----:com.apple.iTunes:SERIES-PART"] = [position.encode()]
    audio.save()


def _record(**overrides):
    rec = {"asin": "B0B8KTYGWF", "title": "The Tagged Book",
           "author": "Ann Author", "narrator": "Nina Narrator",
           "series": "", "series_position": "", "genre": "",
           "year": "2024", "description": "", "cover_url": "",
           "chapters": [], "runtime_seconds": 2.0,
           "runtime_minutes": 2.0 / 60, "source": "audnexus",
           "source_label": ""}
    rec.update(overrides)
    return rec


def _raise(exc):
    return lambda *a, **k: (_ for _ in ()).throw(exc)


# --- interactive chain: title -> Audible ID -> Apple -----------------------

def test_interactive_title_miss_researches_by_filename_asin(monkeypatch):
    logs = []
    monkeypatch.setattr(
        meta_mod, "search",
        _raise(meta_mod.AudnexusNoMatchError("audnexus: no match")))
    monkeypatch.setattr(
        meta_mod, "fetch_by_asin",
        lambda asin, url="", log=None: _record(
            asin=asin, title="Double or Nothing", author="Cindy Steel",
            series="A Pride and Pranks Romance", series_position="2"))
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        _raise(AssertionError("Apple must not run after an ASIN match")))
    result = meta_mod.search_with_apple_fallback(
        "Double or Nothing", "Cindy Steel", 3600,
        log=lambda level, msg: logs.append(msg),
        asin_texts=["Double or Nothing_B0B8KTYGWF_LC_128_44100_Stereo.m4b"])
    assert result["title"] == "Double or Nothing"
    assert result["series_position"] == "2"
    assert result["source"] == "audnexus"
    assert result["source_label"] == "Matched by Audible ID B0B8KTYGWF"
    assert any("re-searching by Audible ID B0B8KTYGWF" in m for m in logs)


def test_interactive_asin_in_title_text(monkeypatch):
    monkeypatch.setattr(
        meta_mod, "search",
        _raise(meta_mod.AudnexusNoMatchError("audnexus: no match")))
    seen = []
    monkeypatch.setattr(
        meta_mod, "fetch_by_asin",
        lambda asin, url="", log=None: seen.append(asin) or _record())
    result = meta_mod.search_with_apple_fallback(
        "100 Poems Every Chil_B0CY8ZP2H5_LC_128_44100_Stereo", "", 3600)
    assert seen == ["B0CY8ZP2H5"]
    assert result["source"] == "audnexus"


def test_interactive_asin_failure_continues_to_apple(monkeypatch):
    monkeypatch.setattr(
        meta_mod, "search",
        _raise(meta_mod.AudnexusNoMatchError("audnexus: no match")))
    monkeypatch.setattr(
        meta_mod, "fetch_by_asin",
        _raise(ValueError("audnexus: no book found for ASIN (HTTP 404)")))
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        lambda *a, **k: _record(source="apple-books", asin=""))
    result = meta_mod.search_with_apple_fallback(
        "Double or Nothing", "Cindy Steel", 3600,
        asin_texts=["Double or Nothing_B0B8KTYGWF_LC_128_44100_Stereo.m4b"])
    assert result["source"] == "apple-books"


def test_interactive_no_asin_chain_unchanged(monkeypatch):
    monkeypatch.setattr(
        meta_mod, "search",
        _raise(meta_mod.AudnexusNoMatchError("audnexus: no match")))
    monkeypatch.setattr(
        meta_mod, "fetch_by_asin",
        _raise(AssertionError("no ASIN anywhere: fetch must not run")))
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        lambda *a, **k: _record(source="apple-books", asin=""))
    result = meta_mod.search_with_apple_fallback(
        "Birth of the Beast", "RinoZ", 3600,
        asin_texts=["Birth of the Beast - A Chrysalis Short Story.mp3"])
    assert result["source"] == "apple-books"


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
        "id": "asinjob", "status": "created",
        "folder": str(tmp_path / "inbox"),
        "files": [{
            "name": "Double or Nothing_B0B8KTYGWF_LC_128_44100_Stereo.m4b",
            "path": str(tmp_path / "inbox" /
                        "Double or Nothing_B0B8KTYGWF_LC_128_44100_Stereo.m4b"),
            "duration": 3600}],
        "metadata": {"title": "Double or Nothing", "author": "Cindy Steel"},
        "metadata_source": "filename-guess",
    }
    app_mod.save_job(job)
    yield app_mod.app.test_client(), job
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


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


def test_interactive_endpoint_uses_filename_asin(client):
    c, job = client
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append(url)
        if url.endswith("/books/search"):
            return _Resp([])  # title search: positive no-match
        if url.endswith("/chapters"):
            return _Resp({"chapters": [{"title": "One",
                                        "startOffsetMs": 0,
                                        "lengthMs": 3600000}]})
        if url.endswith("/books/B0B8KTYGWF"):
            return _Resp({
                "asin": "B0B8KTYGWF", "title": "Double or Nothing",
                "authors": [{"name": "Cindy Steel"}],
                "narrators": [{"name": "Nina Narrator"}],
                "seriesPrimary": {"name": "A Pride and Pranks Romance",
                                  "position": "2"},
                "releaseDate": "2022-01-01", "runtimeLengthMin": 60,
            })
        raise AssertionError(f"unexpected URL {url}")

    with mock.patch.object(meta_mod.requests, "get", side_effect=fake_get):
        resp = c.post(f"/api/jobs/{job['id']}/metadata", json={
            "title": "Double or Nothing", "author": "Cindy Steel"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["metadata"]["source"] == "audnexus"
    assert body["metadata"]["source_label"] == \
        "Matched by Audible ID B0B8KTYGWF"
    assert body["metadata"]["series_position"] == "2"
    assert body["metadata"]["lookup_status"] == "accepted"
    assert not any("itunes" in url for url in calls)


# --- queue-time chain -------------------------------------------------------

def test_queue_asin_failure_falls_through_to_title_search(
        tmp_path, monkeypatch):
    path = tmp_path / "The Tagged Book_B0B8KTYGWF_LC_128_44100_Stereo.mp3"
    _tone(path)
    _tag_mp3(path)
    monkeypatch.setattr(meta_mod, "fetch_by_asin",
                        _raise(ValueError("audnexus: no book found (404)")))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _record(series="Ember Cycle",
                                                series_position="3"))
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        _raise(AssertionError("title hit: Apple must not run")))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "auto_queue"
    assert got["issues"] == []
    assert got["metadata"]["series"] == "Ember Cycle"
    assert got["metadata"]["lookup_status"] == "accepted"


def test_queue_audnexus_no_match_falls_back_to_apple(tmp_path, monkeypatch):
    path = tmp_path / "Ann Author - The Ember Gate.mp3"
    _tone(path)
    monkeypatch.setattr(
        meta_mod, "search_best",
        _raise(meta_mod.AudnexusNoMatchError("audnexus: no match")))
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        lambda *a, **k: _record(
            asin="", title="The Ember Gate", source="apple-books",
            source_label="Found on Apple Books — not in Audible's catalog",
            series="Ember Cycle", series_position="3",
            cover_url="https://example.test/cover.jpg"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "auto_queue"
    assert got["issues"] == []
    assert got["metadata"]["title"] == "The Ember Gate"
    assert got["metadata"]["author"] == "Ann Author"
    assert got["metadata"]["series"] == "Ember Cycle"
    assert got["metadata_source"] == "apple-books"
    assert got["metadata"]["lookup_status"] == "accepted"
    assert got["cover_source"] == "lookup"


def test_queue_apple_miss_routes_to_review(tmp_path, monkeypatch):
    path = tmp_path / "mystery.mp3"
    _tone(path)
    monkeypatch.setattr(
        meta_mod, "search_best",
        _raise(meta_mod.AudnexusNoMatchError("audnexus: no match")))
    monkeypatch.setattr(meta_mod, "search_apple_books",
                        _raise(ValueError("apple-books: no confident match")))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert any("title" in i.lower() for i in got["issues"])
    assert any("author" in i.lower() for i in got["issues"])
    assert got["metadata"]["lookup_status"] == "none"


def test_queue_transport_failure_does_not_call_apple(tmp_path, monkeypatch):
    path = tmp_path / "Ann Author - The Ember Gate.mp3"
    _tone(path)
    monkeypatch.setattr(
        meta_mod, "search_best",
        _raise(meta_mod.requests.ConnectionError("offline")))
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        _raise(AssertionError("audnexus down is not a no-match")))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"  # guess alone is not confirmed


# --- embedded series evidence ------------------------------------------------

def test_read_embedded_series_atoms_m4b(tmp_path):
    path = tmp_path / "book.m4b"
    _tone(path)
    _tag_m4b(path, series=("Ember Cycle", "3"))
    got = single_mod.read_embedded(str(path))
    assert got["series"] == "Ember Cycle"
    assert got["series_position"] == "3"


def test_read_embedded_series_grouping_mp3(tmp_path):
    path = tmp_path / "book.mp3"
    _tone(path)
    _tag_mp3(path, grouping="Ember Cycle, Book 3")
    got = single_mod.read_embedded(str(path))
    assert got["series"] == "Ember Cycle"
    assert got["series_position"] == "3"


def test_read_embedded_series_txxx_mp3(tmp_path):
    path = tmp_path / "book.mp3"
    _tone(path)
    _tag_mp3(path, series=("Ember Cycle", "3"))
    got = single_mod.read_embedded(str(path))
    assert got["series"] == "Ember Cycle"
    assert got["series_position"] == "3"


# --- confidence comparison -----------------------------------------------------

def test_confidence_author_mismatch_routes_to_review(tmp_path, monkeypatch):
    path = tmp_path / "book.mp3"
    _tone(path)
    _tag_mp3(path)  # Ann Author
    monkeypatch.setattr(
        meta_mod, "search_best",
        lambda *a, **k: _record(author="Bob Author",
                                series="Wrong Series",
                                series_position="1"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert any("Bob Author" in i and "Ann Author" in i
               for i in got["issues"])
    # Embedded fields kept; the found record was not applied.
    assert got["metadata"]["author"] == "Ann Author"
    assert got["metadata"]["series"] == ""
    assert got["metadata"]["lookup_status"] == "rejected"
    assert got["metadata_source"] == "embedded"


def test_confidence_series_mismatch_routes_to_review(tmp_path, monkeypatch):
    path = tmp_path / "book.m4b"
    _tone(path)
    _tag_m4b(path, series=("Ember Cycle", "3"))
    monkeypatch.setattr(
        meta_mod, "search_best",
        lambda *a, **k: _record(series="Other Cycle",
                                series_position="3"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert any("Other Cycle" in i and "Ember Cycle" in i
               for i in got["issues"])
    assert got["metadata"]["series"] == "Ember Cycle"
    assert got["metadata"]["lookup_status"] == "rejected"


def test_confidence_series_position_mismatch_routes_to_review(
        tmp_path, monkeypatch):
    path = tmp_path / "book.m4b"
    _tone(path)
    _tag_m4b(path, series=("Ember Cycle", "3"))
    monkeypatch.setattr(
        meta_mod, "search_best",
        lambda *a, **k: _record(series="Ember Cycle",
                                series_position="4"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert any("book 4" in i and "book 3" in i for i in got["issues"])


def test_confidence_radically_different_title_routes_to_review(
        tmp_path, monkeypatch):
    path = tmp_path / "book.mp3"
    _tone(path)
    _tag_mp3(path)
    monkeypatch.setattr(
        meta_mod, "search_best",
        lambda *a, **k: _record(title="Completely Elsewhere"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert any("Completely Elsewhere" in i and "The Tagged Book" in i
               for i in got["issues"])
    assert got["metadata"]["title"] == "The Tagged Book"
    assert got["metadata"]["lookup_status"] == "rejected"


def test_confidence_packaging_title_differences_pass(tmp_path, monkeypatch):
    # "[2] Title" tags and a subtitle in the found record are the
    # same book, not a conflict.
    path = tmp_path / "book.mp3"
    _tone(path)
    _tag_mp3(path, title="[2] Double or Nothing", author="Cindy Steel")
    monkeypatch.setattr(
        meta_mod, "search_best",
        lambda *a, **k: _record(
            title="Double or Nothing: A Pride and Pranks Romance",
            author="Cindy Steel", series="A Pride and Pranks Romance",
            series_position="2"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "auto_queue"
    assert got["issues"] == []
    assert got["metadata"]["lookup_status"] == "accepted"


def test_confidence_asin_match_agreeing_tags_proceeds(tmp_path, monkeypatch):
    path = tmp_path / "Double or Nothing_B0B8KTYGWF_LC_128_44100_Stereo.mp3"
    _tone(path)
    _tag_mp3(path, title="Double or Nothing", author="Cindy Steel")
    monkeypatch.setattr(
        meta_mod, "fetch_by_asin",
        lambda asin, url="": _record(
            title="Double or Nothing", author="Cindy Steel",
            series="A Pride and Pranks Romance", series_position="2"))
    monkeypatch.setattr(
        meta_mod, "search_best",
        _raise(AssertionError("ASIN hit: title search must not run")))
    monkeypatch.setattr(
        meta_mod, "search_apple_books",
        _raise(AssertionError("ASIN hit: Apple must not run")))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "auto_queue"
    assert got["issues"] == []
    assert got["metadata"]["series_position"] == "2"


def test_confidence_asin_match_contradicting_tags_reviews(
        tmp_path, monkeypatch):
    # The ID came from the filename, but the tags flatly disagree:
    # a mislabeled file is worth a human's eyes.
    path = tmp_path / "Double or Nothing_B0B8KTYGWF_LC_128_44100_Stereo.mp3"
    _tone(path)
    _tag_mp3(path, title="Double or Nothing", author="Someone Else")
    monkeypatch.setattr(
        meta_mod, "fetch_by_asin",
        lambda asin, url="": _record(title="Double or Nothing",
                                     author="Cindy Steel"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert any("Cindy Steel" in i and "Someone Else" in i
               for i in got["issues"])
    assert got["metadata"]["author"] == "Someone Else"


def test_confidence_truncated_filename_guess_passes(tmp_path, monkeypatch):
    # Audible filenames truncate the title; the guess disagreeing
    # a little is not evidence of a wrong match.
    path = tmp_path / "100 Poems Every Chil_B0CY8ZP2H5_LC_128_44100_Stereo.mp3"
    _tone(path)
    monkeypatch.setattr(
        meta_mod, "fetch_by_asin",
        lambda asin, url="": _record(
            asin=asin,
            title="100 Poems Every Child -and adult- Should Know",
            author="Valeska Matti"))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "auto_queue"
    assert got["issues"] == []
    assert got["metadata"]["author"] == "Valeska Matti"


# --- build-time guard -----------------------------------------------------------

def test_build_time_merge_never_overwrites_identity():
    meta = {"title": "Edited Title", "author": "Edited Author",
            "series": "Edited Series", "series_position": "2",
            "narrator": "Kept Narrator", "asin": "B0B8KTYGWF"}
    result = _record(title="Found Title", author="Found Author",
                     series="Found Series", series_position="9",
                     narrator="Found Narrator",
                     cover_url="https://example.test/c.jpg",
                     chapters=[{"title": "One"}])
    merged = app_mod._merge_build_time_lookup(meta, result)
    assert merged["title"] == "Edited Title"
    assert merged["author"] == "Edited Author"
    assert merged["series"] == "Edited Series"
    assert merged["series_position"] == "2"
    assert merged["narrator"] == "Kept Narrator"
    # Blanks still fill.
    assert merged["cover_url"] == "https://example.test/c.jpg"
    assert merged["chapters"] == [{"title": "One"}]


@pytest.mark.parametrize("source,status,allowed", [
    ("audnexus", "accepted", False),
    ("apple-books", "accepted", False),
    ("manual", "manual", False),
    ("embedded", "rejected", False),
    ("filename-guess", "rejected", False),
    ("filename-guess", "none", True),
    ("folder-name", None, True),
    ("embedded", "none", True),
])
def test_build_time_lookup_allowed(source, status, allowed):
    job = {"metadata_source": source}
    meta = {"asin": "B0B8KTYGWF", "lookup_status": status}
    assert app_mod._build_time_lookup_allowed(job, meta) is allowed
    assert app_mod._build_time_lookup_allowed(job, {"asin": ""}) is False
