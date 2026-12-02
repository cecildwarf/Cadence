"""Re-sort + the scroll-reorder bug.

The old touch-drag handler moved a file one slot for every 64px
of finger travel on a file row — scrolling through a long book
scrambled it, with no way back. Scrolling must never reorder,
and a scrambled job must be recoverable with one tap: POST
/api/jobs/<id>/resort re-runs auto-sort over the job's files.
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


def _names(job):
    return [f["name"] for f in job["files"]]


def test_resort_restores_auto_sort_order(client):
    c, _tmp = client
    job = c.post("/api/jobs", json={"folder": "Fyre"}).get_json()["job"]
    assert _names(job) == ["Fyre D01 T01.mp3", "Fyre D01 T02.mp3",
                           "Fyre D01 T03.mp3"]
    # Scramble the order the way the old scroll bug did (T03 before T02).
    scrambled = list(reversed(job["files"]))
    resp = c.post(f"/api/jobs/{job['id']}/fields",
                  json={"files": scrambled})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert _names(resp.get_json()["job"]) == [
        "Fyre D01 T03.mp3", "Fyre D01 T02.mp3", "Fyre D01 T01.mp3"]
    resp = c.post(f"/api/jobs/{job['id']}/resort")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    fixed = resp.get_json()["job"]
    assert _names(fixed) == ["Fyre D01 T01.mp3", "Fyre D01 T02.mp3",
                             "Fyre D01 T03.mp3"]
    assert fixed["warnings"] == job["warnings"]


def test_resort_keeps_edited_chapter_titles(client):
    c, _tmp = client
    job = c.post("/api/jobs", json={"folder": "Fyre"}).get_json()["job"]
    files = job["files"]
    files[1]["chapter_title"] = "My custom chapter"
    c.post(f"/api/jobs/{job['id']}/fields", json={"files": files})
    fixed = c.post(f"/api/jobs/{job['id']}/resort").get_json()["job"]
    assert fixed["files"][1]["chapter_title"] == "My custom chapter"


def test_resort_unknown_job_is_404(client):
    c, _tmp = client
    resp = c.post("/api/jobs/nope/resort")
    assert resp.status_code == 404


def test_no_touch_drag_handlers_left_in_front_end():
    """Scrolling a file list must not move files: no touchmove /
    touchstart drag handling may remain in app.js, and file rows
    must hand vertical touch scrolling to the browser."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(root, "static", "app.js")).read()
    assert 'addEventListener("touchmove"' not in js
    assert 'addEventListener("touchstart"' not in js
    css = open(os.path.join(root, "static", "style.css")).read()
    assert "touch-action: pan-y" in css
