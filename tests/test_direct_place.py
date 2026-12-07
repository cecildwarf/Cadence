"""Direct-place flow: a complete single .m4b is validated at
intake, queued for as-is placement, and lands in Plex without an
encode — with its chapters checked and updated on the way. Also
covers the single-file routes (queue / review) and the health
check's single-file chapter comparison.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import build as build_mod
import cadence_logging as flog
import health as health_mod
import metadata as meta_mod
import single_file as single_mod


def _tone_mp3(path: str, seconds: int = 2) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "libmp3lame", "-b:a", "128k", path],
                   check=True, timeout=120)


def _cover_jpg(path: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "color=c=red:s=16x16:d=1", "-frames:v", "1",
                    path], check=True, timeout=120)


def _complete_m4b(path: str, chapters: list[dict], cover: str,
                  seconds: int = 4) -> None:
    """Tone m4b with real tags + chapters (ffmetadata) + a cover."""
    meta_path = str(path) + ".ffmeta"
    build_mod.write_ffmetadata(
        chapters, meta_path,
        metadata={"title": "The Tagged Book",
                  "artist": "Nina Narrator",
                  "album_artist": "Ann Author"})
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-i", meta_path, "-map", "0:a", "-map_metadata", "1",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)
    os.remove(meta_path)
    covered = str(path) + ".covered.m4b"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path),
                    "-i", cover, "-map", "0:a", "-map", "1:v",
                    "-c", "copy", "-disposition:v", "attached_pic",
                    "-map_metadata", "0", covered],
                   check=True, timeout=120)
    os.replace(covered, str(path))


def _tag_mp3(path: str) -> None:
    from mutagen.id3 import ID3, TIT2, TPE1, TPE2
    tags = ID3()
    tags.add(TIT2(encoding=3, text="The Tagged Book"))
    tags.add(TPE1(encoding=3, text="Nina Narrator"))
    tags.add(TPE2(encoding=3, text="Ann Author"))
    tags.save(path)


def _lookup_record(**overrides):
    rec = {"asin": "B00BW9HUF6", "title": "The Tagged Book",
           "author": "Ann Author", "narrator": "Nina Narrator",
           "series": "", "series_position": "", "genre": "",
           "year": "2020", "description": "", "cover_url": "",
           "chapters": [{"title": "Prologue", "start": 0, "length": 2000,
                         "start_sec": 0, "length_sec": 2.0},
                        {"title": "One", "start": 2000, "length": 2000,
                         "start_sec": 2.0, "length_sec": 2.0}],
           "runtime_seconds": 4.0, "runtime_minutes": 4.0 / 60,
           "source": "audnexus"}
    rec.update(overrides)
    return rec


def _no_lookup(monkeypatch):
    monkeypatch.setattr(meta_mod, "fetch_by_asin",
                        lambda asin, url="": (_ for _ in ()).throw(
                            ValueError("no ASIN match")))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: (_ for _ in ()).throw(
                            ValueError("no search match")))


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
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(data_dir / "settings.json"))
    app_mod.SETTINGS.update({
        "inbox_dir": str(inbox), "output_dir": str(out),
        "temp_dir": str(data_dir / "temp"), "timezone": "UTC",
    })
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    yield app_mod.app.test_client(), tmp_path
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


TWO_CHAPTERS = [{"title": "Prologue", "duration": 2.0},
                {"title": "One", "duration": 2.0}]


def test_single_m4b_direct_route_and_place(client, monkeypatch):
    api, tmp = client
    cover = tmp / "cover.jpg"
    _cover_jpg(str(cover))
    book = tmp / "inbox" / "book.m4b"
    _complete_m4b(str(book), TWO_CHAPTERS, str(cover))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    resp = api.post("/api/jobs", json={"file": "book.m4b"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["route"] == "direct"
    job = data["job"]
    assert job["direct_place"] is True
    assert job["status"] == "queued"

    app_mod._place_direct(job["id"])
    job = app_mod.load_job(job["id"])
    assert job["status"] == "done"
    dest = tmp / "out" / "Ann Author" / "The Tagged Book" / "The Tagged Book (2020).m4b"
    assert dest.exists()
    assert [c["title"] for c in build_mod.probe_chapters(str(dest))] == \
        ["Prologue", "One"]
    moved = tmp / "inbox" / "Processed" / "Ann Author" / "The Tagged Book" / "book.m4b"
    assert moved.exists()
    assert not book.exists()


def test_direct_place_keeps_embedded_chapters(client, monkeypatch):
    api, tmp = client
    cover = tmp / "cover.jpg"
    _cover_jpg(str(cover))
    book = tmp / "inbox" / "book.m4b"
    _complete_m4b(str(book), [{"title": "Chapter 1", "duration": 4.0}],
                  str(cover))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    resp = api.post("/api/jobs", json={"file": "book.m4b"})
    assert resp.get_json()["route"] == "direct"
    job_id = resp.get_json()["job"]["id"]
    app_mod._place_direct(job_id)
    # Embedded chapters are never replaced by the metadata list —
    # but the count disagrees with the book's list, so the health
    # check holds the file in Review for approval instead of
    # placing it, with its own chapters intact.
    job = app_mod.load_job(job_id)
    assert job["status"] == "needs_health_review"
    assert job["review_path"]
    assert os.path.exists(job["review_path"])
    assert [c["title"] for c in build_mod.probe_chapters(
        str(job["review_path"]))] == ["Chapter 1"]
    dest = tmp / "out" / "Ann Author" / "The Tagged Book" / "The Tagged Book (2020).m4b"
    assert not dest.exists()
    assert book.exists()  # original stays in source while held


def test_direct_place_writes_metadata_chapters_when_none_embedded(
        client, monkeypatch):
    api, tmp = client
    cover = tmp / "cover.jpg"
    _cover_jpg(str(cover))
    book = tmp / "inbox" / "book.m4b"
    _complete_m4b(str(book), [], str(cover))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    resp = api.post("/api/jobs", json={"file": "book.m4b"})
    assert resp.get_json()["route"] == "direct"
    job_id = resp.get_json()["job"]["id"]
    app_mod._place_direct(job_id)
    dest = tmp / "out" / "Ann Author" / "The Tagged Book" / "The Tagged Book (2020).m4b"
    assert [c["title"] for c in build_mod.probe_chapters(str(dest))] == \
        ["Prologue", "One"]


def test_direct_place_prefixes_title_when_rewriting(
        client, monkeypatch):
    api, tmp = client
    cover = tmp / "cover.jpg"
    _cover_jpg(str(cover))
    book = tmp / "inbox" / "book.m4b"
    _complete_m4b(str(book), [], str(cover))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record(
                            series="Septimus Heap", series_position="7"))
    resp = api.post("/api/jobs", json={"file": "book.m4b"})
    assert resp.get_json()["route"] == "direct"
    job_id = resp.get_json()["job"]["id"]
    app_mod._place_direct(job_id)
    job = app_mod.load_job(job_id)
    assert job["status"] == "done"
    dest = job["output_path"]
    assert os.path.exists(dest)
    assert build_mod.probe_format_tags(dest).get("title") == \
        "[7] The Tagged Book"
    assert build_mod.probe_format_tags(dest).get("album") == \
        "[7] The Tagged Book"


def test_direct_place_held_when_health_fails(client, monkeypatch):
    api, tmp = client
    cover = tmp / "cover.jpg"
    _cover_jpg(str(cover))
    book = tmp / "inbox" / "book.m4b"
    _complete_m4b(str(book), TWO_CHAPTERS, str(cover))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    resp = api.post("/api/jobs", json={"file": "book.m4b"})
    job_id = resp.get_json()["job"]["id"]
    # The metadata later turns out to claim a much longer book.
    job = app_mod.load_job(job_id)
    job["metadata"]["runtime_seconds"] = 400.0
    job["metadata"]["runtime_minutes"] = 400.0 / 60
    app_mod.save_job(job)
    app_mod._place_direct(job_id)
    job = app_mod.load_job(job_id)
    assert job["status"] == "needs_health_review"
    assert job["review_path"]
    assert os.path.exists(job["review_path"])
    assert book.exists()  # original stays in source while held


def test_single_mp3_no_tags_goes_to_review(client, monkeypatch):
    api, tmp = client
    _tone_mp3(str(tmp / "inbox" / "mystery.mp3"))
    _no_lookup(monkeypatch)
    resp = api.post("/api/jobs", json={"file": "mystery.mp3"})
    data = resp.get_json()
    assert data["route"] == "review"
    assert data["job"]["status"] == "created"
    assert data["job"]["validation_issues"]


def test_single_mp3_tagged_queues(client, monkeypatch):
    api, tmp = client
    path = tmp / "inbox" / "book.mp3"
    _tone_mp3(str(path))
    _tag_mp3(str(path))
    _no_lookup(monkeypatch)
    resp = api.post("/api/jobs", json={"file": "book.mp3"})
    data = resp.get_json()
    assert data["route"] == "auto_queue"
    assert data["job"]["status"] == "queued"
    assert data["job"]["direct_place"] is False


def test_one_file_folder_routes(client, monkeypatch):
    api, tmp = client
    cover = tmp / "cover.jpg"
    _cover_jpg(str(cover))
    good = tmp / "inbox" / "goodbook"
    good.mkdir()
    _complete_m4b(str(good / "book.m4b"), TWO_CHAPTERS, str(cover))
    bad = tmp / "inbox" / "badbook"
    bad.mkdir()
    _tone_mp3(str(bad / "mystery.mp3"))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    _no_lookup(monkeypatch)
    # The good folder's lookup is mocked per-file below; first the
    # bad one (no lookup at all) must go to review.
    resp = api.post("/api/jobs", json={"folder": "badbook"})
    assert resp.get_json()["route"] == "review"
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    resp = api.post("/api/jobs", json={"folder": "goodbook"})
    assert resp.get_json()["route"] == "direct"


# --- health check: single-file outputs -------------------------------------

def _health_file(tmp_path, seconds: int = 4):
    path = tmp_path / "out.m4b"
    _complete_m4b(str(path), TWO_CHAPTERS,
                  str(tmp_path / "cover.jpg"))
    return str(path)


def _meta(chapters, runtime):
    return {"title": "Book", "author": "Author",
            "runtime_seconds": runtime,
            "chapters": [{"title": c["title"], "start": c.get("start", 0),
                          "length": c.get("length", 0),
                          "start_sec": c.get("start_sec", 0),
                          "length_sec": c.get("length_sec", 0)}
                         for c in chapters]}


def test_health_single_file_uses_output_chapters(tmp_path):
    _cover_jpg(str(tmp_path / "cover.jpg"))
    out = _health_file(tmp_path)
    files = [{"name": "out.m4b", "path": out, "duration": 4.0,
              "chapter_title": "Chapter 1", "guessed_position": 1}]
    meta = _meta([{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
                  {"title": "One", "start_sec": 2.0, "length_sec": 2.0}],
                 4.0)
    report = health_mod.run_health_check(out, files, meta)
    assert report["verdict"] == "pass"


def test_health_single_file_missing_chapters_fail(tmp_path):
    _cover_jpg(str(tmp_path / "cover.jpg"))
    out = _health_file(tmp_path)
    files = [{"name": "out.m4b", "path": out, "duration": 4.0,
              "chapter_title": "Chapter 1", "guessed_position": 1}]
    meta = _meta([{"title": f"C{i}", "start_sec": i * 0.8,
                   "length_sec": 0.8} for i in range(5)], 4.0)
    report = health_mod.run_health_check(out, files, meta)
    assert report["verdict"] == "fail"
    assert any("5 chapters" in d for d in report["diagnoses"])


def test_health_single_file_no_metadata_limited(tmp_path):
    _cover_jpg(str(tmp_path / "cover.jpg"))
    out = _health_file(tmp_path)
    files = [{"name": "out.m4b", "path": out, "duration": 4.0,
              "chapter_title": "Chapter 1", "guessed_position": 1}]
    report = health_mod.run_health_check(out, files, {})
    assert report["verdict"] == "limited"
