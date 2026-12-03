"""Queue dedup tests — the same folder must never be queued twice.

Cecil queued "02 The Reptile Room" three times and got three
identical NEEDS REVIEW entries; if all three had built, they would
have fought over the same files and output. So:

  * a folder with an active job (waiting for order review, queued,
    building, or waiting for health review) is refused on every
    entry point — POST /api/jobs and POST /api/queue, including a
    second copy of the same folder inside one bulk request;
  * the refusal names the existing job's state and points at the
    Queue tab, and the bulk result reports route "duplicate";
  * a single file is refused the same way when an active job
    already contains that exact file;
  * terminal jobs do NOT block a re-queue: a cancelled or failed
    book can be queued again (and a cleared one is simply gone).
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog
import metadata as meta_mod


def _no_lookup(monkeypatch):
    """No network in these tests: the metadata lookup always
    misses, so single-file routing is decided by the file's own
    tags alone."""
    monkeypatch.setattr(meta_mod, "fetch_by_asin",
                        lambda asin, url="": (_ for _ in ()).throw(
                            ValueError("no match")))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: (_ for _ in ()).throw(
                            ValueError("no match")))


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
    _no_lookup(monkeypatch)
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    yield app_mod.app.test_client(), tmp_path
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def _tag(path: str, title: str) -> None:
    """Embedded title/author, so the file passes single-file
    validation on its own tags."""
    from mutagen.id3 import ID3, TIT2, TPE1, TPE2
    tags = ID3()
    tags.add(TIT2(encoding=3, text=title))
    tags.add(TPE1(encoding=3, text="Test Narrator"))
    tags.add(TPE2(encoding=3, text="Test Author"))
    tags.save(path)


def _book(tmp_path, name, nfiles):
    folder = tmp_path / "inbox" / name
    folder.mkdir(parents=True)
    for i in range(1, nfiles + 1):
        path = str(folder / f"{name} {i:02d}.mp3")
        _tone_mp3(path)
        _tag(path, name)
    return folder


def _jobs_for_folder(c, folder):
    jobs = c.get("/api/jobs").get_json()["jobs"]
    want = os.path.normpath(str(folder))
    return [j for j in jobs
            if os.path.normpath(j.get("folder") or "") == want]


def test_same_folder_twice_via_jobs_api_is_refused(client):
    c, tmp_path = client
    folder = _book(tmp_path, "Reptile Room", 3)
    first = c.post("/api/jobs", json={"folder": "Reptile Room"})
    assert first.status_code == 200, first.get_data(as_text=True)
    assert first.get_json()["route"] == "review"
    second = c.post("/api/jobs", json={"folder": "Reptile Room"})
    assert second.status_code == 400, second.get_data(as_text=True)
    body = second.get_json()
    assert "Already queued" in body["error"]
    assert "Queue tab" in body["error"]
    assert body["duplicate_job_id"] == first.get_json()["job"]["id"]
    assert len(_jobs_for_folder(c, folder)) == 1


def test_queued_single_file_folder_cannot_be_queued_again(client):
    c, tmp_path = client
    folder = _book(tmp_path, "Solo Dup", 1)
    first = c.post("/api/jobs", json={"folder": "Solo Dup"})
    assert first.status_code == 200
    assert first.get_json()["job"]["status"] == "queued"
    second = c.post("/api/jobs", json={"folder": "Solo Dup"})
    assert second.status_code == 400
    assert "Already queued" in second.get_json()["error"]
    assert "already queued" in second.get_json()["error"]
    assert len(_jobs_for_folder(c, folder)) == 1


def test_same_folder_twice_inside_one_bulk_request(client):
    c, tmp_path = client
    folder = _book(tmp_path, "Bulk Dup", 3)
    resp = c.post("/api/queue", json={"items": [
        {"folder": "Bulk Dup"}, {"folder": "Bulk Dup"}]})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["results"][0]["route"] == "review"
    assert body["results"][1]["route"] == "duplicate"
    assert "Already queued" in body["results"][1]["error"]
    assert body["needs_review"] == 1
    assert len(_jobs_for_folder(c, folder)) == 1


def test_bulk_queue_second_request_is_duplicate(client):
    c, tmp_path = client
    folder = _book(tmp_path, "Second Dup", 3)
    first = c.post("/api/queue", json={"items": [{"folder": "Second Dup"}]})
    assert first.get_json()["results"][0]["route"] == "review"
    second = c.post("/api/queue", json={"items": [{"folder": "Second Dup"}]})
    body = second.get_json()
    assert body["results"][0]["route"] == "duplicate"
    assert "Already queued" in body["results"][0]["error"]
    assert body["needs_review"] == 0 and body["queued"] == 0
    assert len(_jobs_for_folder(c, folder)) == 1


def test_single_file_queued_twice_is_refused(client):
    c, tmp_path = client
    _tone_mp3(str(tmp_path / "inbox" / "Lone Dup.mp3"))
    first = c.post("/api/jobs", json={"file": "Lone Dup.mp3"})
    assert first.status_code == 200
    second = c.post("/api/jobs", json={"file": "Lone Dup.mp3"})
    assert second.status_code == 400
    assert "Already queued" in second.get_json()["error"]
    jobs = c.get("/api/jobs").get_json()["jobs"]
    assert len(jobs) == 1


def test_cancelled_job_can_be_queued_again(client):
    c, tmp_path = client
    _book(tmp_path, "Retry Book", 1)
    job_id = c.post("/api/jobs", json={"folder": "Retry Book"}).get_json()["job"]["id"]
    cancelled = c.post(f"/api/queue/{job_id}/cancel")
    assert cancelled.get_json()["job"]["status"] == "cancelled"
    again = c.post("/api/jobs", json={"folder": "Retry Book"})
    assert again.status_code == 200, again.get_data(as_text=True)
    assert again.get_json()["job"]["id"] != job_id


def test_failed_job_can_be_queued_again(client):
    c, tmp_path = client
    _book(tmp_path, "Failed Book", 1)
    job_id = c.post("/api/jobs", json={"folder": "Failed Book"}).get_json()["job"]["id"]
    app_mod._update_job(job_id, status="failed", stage="failed")
    again = c.post("/api/jobs", json={"folder": "Failed Book"})
    assert again.status_code == 200, again.get_data(as_text=True)


def test_different_folders_still_queue_side_by_side(client):
    c, tmp_path = client
    _book(tmp_path, "Book A", 1)
    _book(tmp_path, "Book B", 1)
    resp = c.post("/api/queue", json={"items": [
        {"folder": "Book A"}, {"folder": "Book B"}]})
    body = resp.get_json()
    assert body["queued"] == 2
    assert [r["route"] for r in body["results"]] == ["auto_queue", "auto_queue"]
