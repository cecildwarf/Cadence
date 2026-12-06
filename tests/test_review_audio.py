"""Review audio preview tests.

GET /api/review/<job_id>/audio streams the held file so the
reviewer can hear its beginning and end before approving or
rejecting it. Only a job held for health review, only a file
inside the Review folder, and Range requests work (iOS Safari
needs them to seek and read the duration). The review card
carries a native <audio> element plus "Hear the start" /
"Hear the end" buttons.
"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _tone(path: str, seconds: int = 2) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "libmp3lame", "-b:a", "128k", path],
                   check=True, timeout=600)


def _tone_m4b(path: str, seconds: int = 2) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "aac", "-b:a", "96k", path],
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
    inbox.mkdir(parents=True)
    out.mkdir(parents=True)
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


def _held_job(client, tmp_path, name="Held Book", nfiles=2):
    """A held job, as _run_build leaves it: review file in the
    Review folder, originals still in their source folder."""
    c, _ = client
    review_base = tmp_path / "inbox" / "Review"
    review_path = review_base / "Auth" / name / f"{name}.m4b"
    review_path.parent.mkdir(parents=True)
    _tone_m4b(str(review_path), seconds=4)
    (review_path.parent / "cover.jpg").write_bytes(b"fake cover")
    source = tmp_path / "inbox" / name
    source.mkdir(parents=True, exist_ok=True)
    for i in range(1, nfiles + 1):
        _tone(str(source / f"{name} {i:02d}.mp3"))
    job = {"id": "heldjob01", "status": "needs_health_review",
           "stage": "needs_health_review", "progress_pct": 100,
           "created": "2026-11-24T00:00:00Z",
           "held_at": "2026-11-24T00:00:00Z",
           "folder": str(tmp_path / "inbox" / name),
           "files": [{"path": str(source / f"{name} {i:02d}.mp3"),
                      "name": f"{name} {i:02d}.mp3", "duration": 2.0,
                      "guessed_position": i,
                      "outcome": "original kept in source — held in Review"}
                     for i in range(1, nfiles + 1)],
           "metadata": {"title": name, "author": "Auth",
                        "runtime_seconds": 360.0},
           "output_path": str(tmp_path / "out" / "Auth" / name / f"{name}.m4b"),
           "review_path": str(review_path),
           "review_cover_path": str(review_path.parent / "cover.jpg"),
           "health": {"verdict": "fail", "limited": False,
                      "expected_total": "6h 00m", "actual_total": "4s",
                      "missing": "5h 59m",
                      "diagnoses": ["Expected 6h 00m, got 4s — 5h 59m missing"]}}
    jobs_dir = tmp_path / "data" / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    (jobs_dir / "heldjob01.json").write_text(json.dumps(job))
    return job, review_path, source


def _rewrite_job(tmp_path, **changes):
    path = tmp_path / "data" / "jobs" / "heldjob01.json"
    job = json.loads(path.read_text())
    job.update(changes)
    path.write_text(json.dumps(job))
    return job


def test_unknown_job_returns_404(client):
    c, _ = client
    resp = c.get("/api/review/nope/audio")
    assert resp.status_code == 404, resp.get_data(as_text=True)
    assert resp.get_json()["ok"] is False


def test_job_not_held_returns_404(client, tmp_path):
    c, _ = client
    _held_job(client, tmp_path)
    _rewrite_job(tmp_path, status="done")
    resp = c.get("/api/review/heldjob01/audio")
    assert resp.status_code == 404, resp.get_data(as_text=True)
    assert "only a held" in resp.get_json()["error"]


def test_held_job_with_missing_review_file_returns_404(client, tmp_path):
    c, _ = client
    _job, review_path, _source = _held_job(client, tmp_path)
    os.remove(review_path)
    resp = c.get("/api/review/heldjob01/audio")
    assert resp.status_code == 404, resp.get_data(as_text=True)
    assert "gone" in resp.get_json()["error"]


def test_traversal_job_id_is_refused(client, tmp_path):
    c, _ = client
    _held_job(client, tmp_path)
    resp = c.get("/api/review/../audio")
    assert resp.status_code == 404, resp.get_data(as_text=True)


def test_review_path_outside_review_folder_is_refused(client, tmp_path):
    c, _ = client
    _job, _review_path, _source = _held_job(client, tmp_path)
    outside = tmp_path / "evil.m4b"
    _tone_m4b(str(outside), seconds=2)
    _rewrite_job(tmp_path, review_path=str(outside))
    resp = c.get("/api/review/heldjob01/audio")
    assert resp.status_code == 403, resp.get_data(as_text=True)
    assert "Review folder" in resp.get_json()["error"]


def test_happy_path_streams_audio_mp4(client, tmp_path):
    c, _ = client
    _job, review_path, _source = _held_job(client, tmp_path)
    resp = c.get("/api/review/heldjob01/audio")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.mimetype == "audio/mp4", resp.headers.get("Content-Type")
    assert len(resp.data) > 0
    assert len(resp.data) == os.path.getsize(review_path)


def test_range_request_returns_206_with_content_range(client, tmp_path):
    c, _ = client
    _held_job(client, tmp_path)
    resp = c.get("/api/review/heldjob01/audio",
                 headers={"Range": "bytes=0-99"})
    assert resp.status_code == 206, resp.get_data(as_text=True)
    assert "Content-Range" in resp.headers, resp.headers
    assert resp.headers["Content-Range"].startswith("bytes 0-99/")
    assert len(resp.data) == 100


def test_review_card_has_audio_player_and_hear_buttons():
    js = open(os.path.join(ROOT, "static/app.js")).read()
    review = js.split("async function loadReview()")[1].split("function fmtAge")[0]
    assert "<audio controls preload='metadata'" in review
    assert "/api/review/" in review and "/audio" in review
    assert "Hear the start" in review
    assert "Hear the end" in review
    assert "data-hear-start" in review and "data-hear-end" in review
    assert "loadedmetadata" in review
    assert "Couldn't load audio." in review
    assert "duration" in review and "- 30" in review
    css = open(os.path.join(ROOT, "static/style.css")).read()
    assert ".listen audio" in css
