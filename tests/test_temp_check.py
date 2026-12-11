"""Temp folder health check tests.

Stuck = a finished .m4b staging file ({job}-output.m4b or
{job}-place.m4b) in the temp folder whose job is not active
(failed, cancelled, done, or no job record at all). Files from
active jobs are never listed as stuck. Place retries the move
into the job's recorded Plex destination (refusing when it
already exists); Delete removes the stray file after the UI
confirms. Stuck books are never auto-swept — they are decisions.

Per-job cover temps are the opposite: once a project is finished
(done / failed / cancelled / rejected / held for health review)
or its record is gone, temp/<jobid>-cover.jpg has no further use
(Approve reads the Review copy), so the check sweeps it
automatically and reports the count. Covers for created /
queued / building jobs are kept and listed without a Delete
action. Shared build intermediates (ffmetadata.txt, concat.txt,
...) are never listed or swept — every build overwrites them
under fixed names, so they can never accumulate; listing them
after every build was pure noise. Unrecognized temp files are
never swept either.
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog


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


def _job(tmp_path, job_id, status, title="Flyte", output_path=""):
    job = {"id": job_id, "status": status, "stage": status,
           "folder": "Bk 2 - Flyte",
           "metadata": {"title": title, "author": "Angie Sage"},
           "output_path": output_path or str(tmp_path / "out" / "Flyte.m4b"),
           "created": "2026-12-04T00:00:00+00:00"}
    app_mod.save_job(job)
    return job


def _stage(tmp_path, name, size=1024, age_sec=3 * 86400):
    path = tmp_path / "data" / "temp" / name
    path.write_bytes(b"x" * size)
    old = time.time() - age_sec
    os.utime(path, (old, old))
    return str(path)


def _check(client):
    res = client.get("/api/temp-check")
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert "temp_dir" in data and "stuck" in data and "leftovers" in data
    assert "cleaned_leftovers" in data
    return data


def test_active_job_files_never_listed(client):
    c, tmp_path = client
    _job(tmp_path, "building1", "building")
    _job(tmp_path, "queued1", "queued")
    _stage(tmp_path, "building1-output.m4b")
    _stage(tmp_path, "queued1-place.m4b")
    data = _check(c)
    assert data["stuck"] == []
    assert data["leftovers"] == []


def test_failed_job_file_listed_with_age_size_and_job(client):
    c, tmp_path = client
    _job(tmp_path, "failed1", "failed")
    _stage(tmp_path, "failed1-output.m4b", size=2048, age_sec=3 * 86400)
    data = _check(c)
    assert len(data["stuck"]) == 1
    item = data["stuck"][0]
    assert item["filename"] == "failed1-output.m4b"
    assert item["size"] == 2048
    assert item["age"] == "3d"
    assert item["job_id"] == "failed1"
    assert item["job_title"] == "Flyte"
    assert item["job_status"] == "failed"
    assert item["can_place"] is True
    assert item["destination"] == str(tmp_path / "out" / "Flyte.m4b")


def test_cancelled_and_done_jobs_listed(client):
    c, tmp_path = client
    _job(tmp_path, "cancel1", "cancelled")
    _job(tmp_path, "done1", "done")
    _stage(tmp_path, "cancel1-output.m4b")
    _stage(tmp_path, "done1-place.m4b")
    data = _check(c)
    assert {s["job_id"] for s in data["stuck"]} == {"cancel1", "done1"}


def test_orphan_listed_without_place(client):
    c, tmp_path = client
    _stage(tmp_path, "nope123-output.m4b")
    data = _check(c)
    assert len(data["stuck"]) == 1
    item = data["stuck"][0]
    assert item["job_id"] == "nope123"
    assert item["job_status"] == "unknown"
    assert item["job_title"] == ""
    assert item["can_place"] is False
    assert item["destination"] == ""


def test_place_moves_file_and_marks_job_done(client):
    c, tmp_path = client
    job = _job(tmp_path, "failed2", "failed")
    _stage(tmp_path, "failed2-output.m4b", size=512)
    dest = job["output_path"]
    assert not os.path.exists(dest)
    res = c.post("/api/temp-check/place", json={"filename": "failed2-output.m4b"})
    assert res.status_code == 200
    assert res.get_json()["ok"] is True
    assert os.path.isfile(dest)
    assert not os.path.exists(tmp_path / "data" / "temp" / "failed2-output.m4b")
    assert _check(c)["stuck"] == []
    assert app_mod.load_job("failed2")["status"] == "done"
    assert app_mod.load_job("failed2")["placed_from_temp"] is True


def test_place_refuses_when_destination_exists(client):
    c, tmp_path = client
    job = _job(tmp_path, "failed3", "failed")
    dest = tmp_path / "out" / "Flyte.m4b"
    dest.write_bytes(b"already there")
    _stage(tmp_path, "failed3-output.m4b", size=512)
    res = c.post("/api/temp-check/place", json={"filename": "failed3-output.m4b"})
    assert res.status_code == 409
    assert res.get_json()["ok"] is False
    assert os.path.exists(tmp_path / "data" / "temp" / "failed3-output.m4b")
    assert dest.read_bytes() == b"already there"


def test_place_refuses_orphan_and_active(client):
    c, tmp_path = client
    _stage(tmp_path, "orphan9-place.m4b")
    res = c.post("/api/temp-check/place", json={"filename": "orphan9-place.m4b"})
    assert res.status_code == 409
    _job(tmp_path, "active1", "building")
    _stage(tmp_path, "active1-output.m4b")
    res = c.post("/api/temp-check/place", json={"filename": "active1-output.m4b"})
    assert res.status_code == 409


def test_delete_removes_stuck_file(client):
    c, tmp_path = client
    _job(tmp_path, "failed4", "failed")
    _stage(tmp_path, "failed4-output.m4b", size=256)
    res = c.post("/api/temp-check/delete", json={"filename": "failed4-output.m4b"})
    assert res.status_code == 200
    assert res.get_json()["ok"] is True
    assert not os.path.exists(tmp_path / "data" / "temp" / "failed4-output.m4b")
    assert _check(c)["stuck"] == []
    # Job record is left alone — only the stray file goes.
    assert app_mod.load_job("failed4")["status"] == "failed"


def test_delete_refuses_active_job_file(client):
    c, tmp_path = client
    _job(tmp_path, "active2", "queued")
    _stage(tmp_path, "active2-output.m4b")
    res = c.post("/api/temp-check/delete", json={"filename": "active2-output.m4b"})
    assert res.status_code == 409
    assert os.path.exists(tmp_path / "data" / "temp" / "active2-output.m4b")


def test_shared_intermediates_never_listed(client):
    c, tmp_path = client
    for name in ("ffmetadata.txt", "concat.txt", "output.m4b",
                 "rewrite-ffmetadata.txt"):
        _stage(tmp_path, name, size=64)
    data = _check(c)
    assert data["leftovers"] == []
    assert data["stuck"] == []
    # Not deletable through the endpoint either — they are not
    # listed, so there is nothing to delete.
    res = c.post("/api/temp-check/delete", json={"filename": "ffmetadata.txt"})
    assert res.status_code == 409
    # Still never listed while a build runs.
    _job(tmp_path, "busy1", "building")
    data = _check(c)
    assert data["leftovers"] == []


def test_dead_cover_swept_stuck_still_listed(client):
    c, tmp_path = client
    for name in ("ffmetadata.txt", "concat.txt", "output.m4b",
                 "rewrite-ffmetadata.txt"):
        _stage(tmp_path, name, size=64)
    cover = _stage(tmp_path, "gone-cover.jpg", size=32)
    _job(tmp_path, "failed9", "failed")
    _stage(tmp_path, "failed9-output.m4b", size=512)
    data = _check(c)
    # The orphaned cover cleaned itself up; the stuck book is a
    # decision and stays listed for Place/Delete.
    assert data["leftovers"] == []
    assert data["cleaned_leftovers"] == 1
    assert not os.path.exists(cover)
    assert [s["filename"] for s in data["stuck"]] == ["failed9-output.m4b"]
    # Shared intermediates untouched.
    for name in ("ffmetadata.txt", "concat.txt", "output.m4b",
                 "rewrite-ffmetadata.txt"):
        assert os.path.exists(tmp_path / "data" / "temp" / name)


@pytest.mark.parametrize("status", ["done", "failed", "cancelled",
                                    "rejected", "needs_health_review"])
def test_finished_job_cover_swept(client, status):
    c, tmp_path = client
    job = _job(tmp_path, "finished1", status)
    cover = _stage(tmp_path, "finished1-cover.jpg", size=32)
    # A held book's Review copy is a different file and must
    # survive the sweep untouched.
    review_cover = tmp_path / "review" / "cover.jpg"
    review_cover.parent.mkdir(parents=True)
    review_cover.write_bytes(b"review copy")
    job["review_path"] = str(tmp_path / "review" / "Flyte.m4b")
    app_mod.save_job(job)
    data = _check(c)
    assert data["cleaned_leftovers"] == 1
    assert data["leftovers"] == []
    assert not os.path.exists(cover)
    assert review_cover.read_bytes() == b"review copy"
    # Second check: nothing left to clean, count back to zero.
    assert _check(c)["cleaned_leftovers"] == 0


def test_orphan_cover_swept_without_job_record(client):
    c, tmp_path = client
    cover = _stage(tmp_path, "cf57689e6ab1-cover.jpg", size=32)
    data = _check(c)
    assert data["cleaned_leftovers"] == 1
    assert data["leftovers"] == []
    assert not os.path.exists(cover)


@pytest.mark.parametrize("status", ["created", "queued", "building"])
def test_active_job_cover_kept_and_listed(client, status):
    c, tmp_path = client
    _job(tmp_path, "active9", status)
    cover = _stage(tmp_path, "active9-cover.jpg", size=32)
    data = _check(c)
    assert data["cleaned_leftovers"] == 0
    assert [s["filename"] for s in data["leftovers"]] == ["active9-cover.jpg"]
    item = data["leftovers"][0]
    assert item["job_id"] == "active9"
    assert item["job_status"] == status
    assert item["can_delete"] is False
    assert os.path.exists(cover)
    # And it cannot be deleted out from under the active job.
    res = c.post("/api/temp-check/delete",
                 json={"filename": "active9-cover.jpg"})
    assert res.status_code == 409
    assert os.path.exists(cover)


def test_unrecognized_temp_files_never_swept(client):
    c, tmp_path = client
    names = ("notes.txt", "family.jpg", "cover.jpg", "-cover.jpg",
             "gone-cover.png", "random.m4b")
    for name in names:
        _stage(tmp_path, name, size=32)
    data = _check(c)
    assert data["cleaned_leftovers"] == 0
    assert data["leftovers"] == []
    assert data["stuck"] == []
    for name in names:
        assert os.path.exists(tmp_path / "data" / "temp" / name)


def test_zero_leftovers_reports_zero_cleaned(client):
    c, tmp_path = client
    data = _check(c)
    assert data["cleaned_leftovers"] == 0
    assert data["leftovers"] == []
    assert data["stuck"] == []
    # The quiet line is conditional on a nonzero count.
    app_js = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "static", "app.js")
    with open(app_js) as fh:
        js = fh.read()
    assert "cleaned_leftovers" in js
    assert "Cleaned up " in js
    assert "cleaned > 0" in js


def test_sweep_failure_leaves_cover_listed(client, monkeypatch):
    c, tmp_path = client
    _job(tmp_path, "done9", "done")
    cover = _stage(tmp_path, "done9-cover.jpg", size=32)
    real_remove = os.remove

    def failing_remove(path, *args, **kwargs):
        if str(path).endswith("-cover.jpg"):
            raise PermissionError("read-only")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(app_mod.os, "remove", failing_remove)
    data = _check(c)
    assert data["cleaned_leftovers"] == 0
    assert [s["filename"] for s in data["leftovers"]] == ["done9-cover.jpg"]
    assert data["leftovers"][0]["can_delete"] is True
    assert os.path.exists(cover)


def test_manual_delete_still_works_for_unswept_cover(client):
    # An unrecognized job status is not provably dead, so the
    # cover is listed for a manual decision instead of swept.
    c, tmp_path = client
    _job(tmp_path, "odd1", "mystery")
    cover = _stage(tmp_path, "odd1-cover.jpg", size=32)
    data = _check(c)
    assert data["cleaned_leftovers"] == 0
    assert [s["filename"] for s in data["leftovers"]] == ["odd1-cover.jpg"]
    assert data["leftovers"][0]["can_delete"] is True
    res = c.post("/api/temp-check/delete",
                 json={"filename": "odd1-cover.jpg"})
    assert res.status_code == 200
    assert not os.path.exists(cover)
    assert _check(c)["leftovers"] == []


def test_delete_dead_cover_reports_auto_cleaned(client):
    # Posting Delete for a dead cover without a prior check: the
    # check inside the endpoint sweeps it, and that is success,
    # not a refusal.
    c, tmp_path = client
    _job(tmp_path, "done7", "done")
    cover = _stage(tmp_path, "done7-cover.jpg", size=32)
    res = c.post("/api/temp-check/delete",
                 json={"filename": "done7-cover.jpg"})
    assert res.status_code == 200
    assert res.get_json()["ok"] is True
    assert not os.path.exists(cover)


def test_path_traversal_rejected(client):
    c, tmp_path = client
    for bad in ("../settings.json", "/etc/passwd", "sub/file.m4b"):
        res = c.post("/api/temp-check/delete", json={"filename": bad})
        assert res.status_code in (400, 404)
        res = c.post("/api/temp-check/place", json={"filename": bad})
        assert res.status_code in (400, 404)


def test_place_refuses_outside_output_dir(client):
    c, tmp_path = client
    job = _job(tmp_path, "failed5", "failed",
               output_path=str(tmp_path / "elsewhere" / "Flyte.m4b"))
    _stage(tmp_path, "failed5-output.m4b")
    res = c.post("/api/temp-check/place", json={"filename": "failed5-output.m4b"})
    assert res.status_code == 400
    assert os.path.exists(tmp_path / "data" / "temp" / "failed5-output.m4b")
