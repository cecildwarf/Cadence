"""Browse / process any folder under the media root, not just inbox.

A book that already lives somewhere else — a Completed folder,
the Plex library tree, Processed — must be browsable and
processable in place, without moving it into the inbox first.
Relative (inbox) paths keep working as before.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog


def _tone_mp3(path: str, seconds: int = 2) -> None:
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
    completed = tmp_path / "completed" / "Angie Sage" / "Bk 7 - Fyre"
    completed.mkdir(parents=True)
    inbox.mkdir(parents=True)
    out.mkdir(parents=True)
    for i in range(1, 4):
        _tone_mp3(str(completed / f"Fyre D01 T0{i}.mp3"))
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


def test_browse_absolute_folder_outside_inbox(client):
    c, tmp_path = client
    completed = tmp_path / "completed" / "Angie Sage"
    resp = c.get("/api/browse", query_string={"path": str(completed)})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["path"] == str(completed)
    assert body["audio_files"] == 0  # no loose files in the parent
    names = [e["name"] for e in body["entries"]]
    assert names == ["Bk 7 - Fyre"]
    assert body["entries"][0]["audio_files"] == 3
    assert body["parent"] == str(tmp_path / "completed")


def test_browse_book_folder_shows_direct_files(client):
    c, tmp_path = client
    book = tmp_path / "completed" / "Angie Sage" / "Bk 7 - Fyre"
    body = c.get("/api/browse", query_string={"path": str(book)}).get_json()
    assert body["audio_files"] == 3
    assert [e["name"] for e in body["entries"]] == [
        "Fyre D01 T01.mp3", "Fyre D01 T02.mp3", "Fyre D01 T03.mp3"]


def test_job_from_absolute_folder_outside_inbox(client):
    c, tmp_path = client
    book = str(tmp_path / "completed" / "Angie Sage" / "Bk 7 - Fyre")
    resp = c.post("/api/jobs", json={"folder": book})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["route"] == "review"
    assert body["job"]["folder"] == book
    assert len(body["job"]["files"]) == 3


def test_bulk_queue_absolute_folders_outside_inbox(client):
    c, tmp_path = client
    book = str(tmp_path / "completed" / "Angie Sage" / "Bk 7 - Fyre")
    resp = c.post("/api/queue", json={"items": [{"folder": book}]})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["needs_review"] == 1
    assert body["results"][0]["route"] == "review"


def test_absolute_path_outside_media_root_is_rejected(client, monkeypatch):
    c, tmp_path = client
    monkeypatch.setenv("MOUNTED_ROOT", str(tmp_path))
    outside = "/tmp"
    resp = c.get("/api/browse", query_string={"path": outside})
    assert resp.status_code == 404
    resp = c.post("/api/jobs", json={"folder": outside})
    assert resp.status_code == 404
