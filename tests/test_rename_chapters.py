"""Bulk chapter-title rename tests.

A file's chapter_title becomes that file's [CHAPTER] marker in
the finished .m4b — what Plex shows as the chapter list — so
"Rename" must never run blind: the endpoint plans first (dry
run) and only writes on apply. Modes: "numbered" (Chapter 01,
02, ...) and "metadata" (real book-chapter titles, mapped by
time; files inside one chapter share its title, Part 2/3...).
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog
import chapters as chapters_mod


def _tone_mp3(path: str, seconds: int = 3) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "libmp3lame", "-b:a", "128k", path],
                   check=True, timeout=120)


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
    book = inbox / "Fyre"
    book.mkdir(parents=True)
    inbox.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True)
    for name in ("Fyre D01 T01.mp3", "Fyre D01 T02.mp3", "Fyre D01 T03.mp3"):
        _tone_mp3(str(book / name))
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


def _make_job(c):
    job = c.post("/api/jobs", json={"folder": "Fyre"}).get_json()["job"]
    assert [f["name"] for f in job["files"]] == [
        "Fyre D01 T01.mp3", "Fyre D01 T02.mp3", "Fyre D01 T03.mp3"]
    assert all(f["duration"] > 2.5 for f in job["files"]), job["files"]
    return job


def _titles(job):
    return [f.get("chapter_title") for f in job["files"]]


# --- numbered mode ----------------------------------------------------

def test_numbered_preview_does_not_change_job(client):
    c, _tmp = client
    job = _make_job(c)
    resp = c.post(f"/api/jobs/{job['id']}/rename-chapters",
                  json={"mode": "numbered"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert [p["new"] for p in body["preview"]] == [
        "Chapter 1", "Chapter 2", "Chapter 3"]
    assert body["preview"][0]["file"] == "Fyre D01 T01.mp3"
    # Dry run only: the saved job keeps its creation defaults.
    saved = c.get(f"/api/jobs/{job['id']}").get_json()["job"]
    assert _titles(saved) == ["Chapter 1", "Chapter 2", "Chapter 3"]


def test_numbered_apply_writes_titles(client):
    c, _tmp = client
    job = _make_job(c)
    resp = c.post(f"/api/jobs/{job['id']}/rename-chapters",
                  json={"mode": "numbered", "apply": True})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert _titles(resp.get_json()["job"]) == [
        "Chapter 1", "Chapter 2", "Chapter 3"]
    saved = c.get(f"/api/jobs/{job['id']}").get_json()["job"]
    assert _titles(saved) == ["Chapter 1", "Chapter 2", "Chapter 3"]


def test_numbered_titles_are_plain_numbers_not_padded():
    files = [{"name": f"f{i:03d}.mp3", "duration": 1.0} for i in range(150)]
    planned, _ = chapters_mod.plan_rename(files, [], "numbered")
    assert planned[0]["new"] == "Chapter 1"
    assert planned[149]["new"] == "Chapter 150"


def test_job_creation_defaults_titles_to_chapter_numbers(client):
    c, _tmp = client
    job = _make_job(c)
    assert _titles(job) == ["Chapter 1", "Chapter 2", "Chapter 3"]


# --- metadata mode ----------------------------------------------------

def test_metadata_maps_by_time_with_part_suffix(client):
    c, _tmp = client
    job = _make_job(c)
    # Two 4-second book chapters; 3-second files start at ~0, ~3, ~6.
    chapters = [
        {"title": "The Darke", "start_sec": 0, "length_sec": 4},
        {"title": "Magyk", "start_sec": 4, "length_sec": 4},
    ]
    resp = c.post(f"/api/jobs/{job['id']}/fields",
                  json={"metadata": {"chapters": chapters}})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    resp = c.post(f"/api/jobs/{job['id']}/rename-chapters",
                  json={"mode": "metadata", "apply": True})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert _titles(resp.get_json()["job"]) == [
        "The Darke", "The Darke · Part 2", "Magyk"]


def test_metadata_without_chapters_is_a_clear_400(client):
    c, _tmp = client
    job = _make_job(c)
    resp = c.post(f"/api/jobs/{job['id']}/rename-chapters",
                  json={"mode": "metadata"})
    assert resp.status_code == 400
    assert "No chapter list" in resp.get_json()["error"]


def test_metadata_chapters_without_lengths_are_unusable():
    files = [{"name": "a.mp3", "duration": 5.0}]
    chapters = [{"title": "Intro", "start_sec": 0, "length_sec": 0}]
    with pytest.raises(ValueError, match="No chapter list"):
        chapters_mod.plan_rename(files, chapters, "metadata")


# --- errors / wiring --------------------------------------------------

def test_rename_unknown_mode_and_unknown_job(client):
    c, _tmp = client
    job = _make_job(c)
    assert c.post(f"/api/jobs/{job['id']}/rename-chapters",
                  json={"mode": "fancy"}).status_code == 400
    assert c.post("/api/jobs/nope/rename-chapters",
                  json={"mode": "numbered"}).status_code == 404


def test_rename_controls_exist_in_front_end():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    html = open(os.path.join(root, "templates", "index.html")).read()
    for ident in ("rename-book-btn", "rename-numbered-btn",
                  "rename-preview", "rename-confirm-btn",
                  "rename-cancel-btn"):
        assert ident in html, f"missing {ident} in index.html"
    js = open(os.path.join(root, "static", "app.js")).read()
    assert "rename-chapters" in js
    assert "apply: true" in js
