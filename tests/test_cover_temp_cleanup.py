"""Downloaded cover temps must not accumulate.

Both runners download lookup cover art to temp/<jobid>-cover.jpg,
then embed it and/or copy it beside the output — or into Review
for a held book, which is the copy Approve reads. The temp
original was never deleted, so every job with a lookup cover
left one orphan behind in the Temp folder list. It is now
removed when the runner exits, in every end state (done, held,
failed, cancelled), and only ever that exact temp file — a
sibling cover in the source folder is never touched.
"""
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog


def _tone(path: str, codec_args, seconds: int = 2) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}"]
                   + codec_args + [path],
                   check=True, timeout=120)


def _jpeg_bytes(tmp_path) -> bytes:
    path = tmp_path / "fixture-cover.jpg"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "color=c=purple:s=32x32:d=1",
                    "-frames:v", "1", str(path)],
                   check=True, timeout=120)
    return path.read_bytes()


@pytest.fixture(autouse=True)
def _freeze_runner():
    app_mod.QUEUE_RUNNER_ENABLED = False
    yield
    app_mod.QUEUE_RUNNER_ENABLED = True


@pytest.fixture()
def env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    inbox = tmp_path / "inbox"
    out = tmp_path / "out"
    inbox.mkdir(parents=True)
    out.mkdir(parents=True)
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH",
                        str(data_dir / "settings.json"))
    app_mod.SETTINGS.update({
        "inbox_dir": str(inbox), "output_dir": str(out),
        "processed_dir": str(tmp_path / "processed"),
        "review_dir": str(tmp_path / "review"),
        "temp_dir": str(data_dir / "temp"), "timezone": "UTC",
    })
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    cover = _jpeg_bytes(tmp_path)

    def fake_get(url, timeout=None):
        return SimpleNamespace(content=cover,
                               raise_for_status=lambda: None)

    monkeypatch.setattr(app_mod.requests, "get", fake_get)
    yield tmp_path, cover
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def _save_job(job_id, folder, files, runtime_seconds):
    job = {
        "id": job_id, "status": "queued", "stage": "queued",
        "progress_pct": 0, "created": "2026-12-11T00:00:00+00:00",
        "folder": str(folder), "files": files,
        "metadata": {"title": "Cover Book", "author": "Ann Author",
                     "year": "2020", "chapters": [],
                     "runtime_seconds": runtime_seconds,
                     "cover_url": "https://example.invalid/cover.jpg"},
        "cancel_requested": False,
    }
    app_mod.save_job(job)
    return job


def _temp_cover(tmp_path, job_id):
    return tmp_path / "data" / "temp" / f"{job_id}-cover.jpg"


def _direct_job(env, job_id, runtime_seconds, sibling=False):
    tmp_path, _cover = env
    folder = tmp_path / "inbox" / "Cover Book"
    folder.mkdir(parents=True)
    book = folder / "book.m4b"
    _tone(str(book), ["-c:a", "aac", "-b:a", "96k"])
    if sibling:
        (folder / "cover.jpg").write_bytes(b"sibling cover")
    _save_job(job_id, folder,
              [{"path": str(book), "name": "book.m4b", "duration": 2.0,
                "embedded_chapters": []}],
              runtime_seconds)
    return folder


def test_direct_place_done_removes_downloaded_cover_temp(env):
    tmp_path, cover = env
    _direct_job(env, "directdone", runtime_seconds=2.0)
    app_mod._place_direct("directdone")
    job = app_mod.load_job("directdone")
    assert job["status"] == "done", job
    dest_cover = os.path.join(os.path.dirname(job["output_path"]),
                              "cover.jpg")
    assert open(dest_cover, "rb").read() == cover
    assert not _temp_cover(tmp_path, "directdone").exists()


def test_direct_place_held_removes_temp_and_approve_uses_review_copy(env):
    tmp_path, cover = env
    _direct_job(env, "directheld", runtime_seconds=400.0)
    app_mod._place_direct("directheld")
    job = app_mod.load_job("directheld")
    assert job["status"] == "needs_health_review", job
    # The Review copy is what Approve needs; the temp is gone.
    assert open(job["review_cover_path"], "rb").read() == cover
    assert not _temp_cover(tmp_path, "directheld").exists()
    resp = app_mod.app.test_client().post(
        "/api/jobs/directheld/approve", json={"note": "checked"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job = app_mod.load_job("directheld")
    assert job["status"] == "done", job
    dest_cover = os.path.join(os.path.dirname(job["output_path"]),
                              "cover.jpg")
    assert open(dest_cover, "rb").read() == cover


def test_direct_place_sibling_cover_is_never_deleted(env):
    _tmp_path, _cover = env
    folder = _direct_job(env, "directsibling", runtime_seconds=2.0,
                         sibling=True)
    app_mod._place_direct("directsibling")
    assert app_mod.load_job("directsibling")["status"] == "done"
    assert (folder / "cover.jpg").read_bytes() == b"sibling cover"


def _build_job(env, job_id):
    tmp_path, _cover = env
    folder = tmp_path / "inbox" / "Cover Book"
    folder.mkdir(parents=True)
    files = []
    for i in (1, 2):
        path = folder / f"part {i}.mp3"
        _tone(str(path), ["-c:a", "libmp3lame", "-b:a", "128k"])
        files.append({"path": str(path), "name": path.name,
                      "duration": 2.0, "chapter_title": f"Chapter {i}"})
    _save_job(job_id, folder, files, runtime_seconds=4.0)


def test_build_done_removes_downloaded_cover_temp(env):
    tmp_path, cover = env
    _build_job(env, "builddone")
    app_mod._run_build("builddone")
    job = app_mod.load_job("builddone")
    assert job["status"] == "done", job
    dest_cover = os.path.join(os.path.dirname(job["output_path"]),
                              "cover.jpg")
    assert open(dest_cover, "rb").read() == cover
    assert not _temp_cover(tmp_path, "builddone").exists()


def test_build_failed_after_download_removes_cover_temp(env, monkeypatch):
    tmp_path, _cover = env
    _build_job(env, "buildfailed")

    def boom(*args, **kwargs):
        raise app_mod.build_mod.BuildError("encode exploded")

    monkeypatch.setattr(app_mod.build_mod, "build_m4b", boom)
    app_mod._run_build("buildfailed")
    assert app_mod.load_job("buildfailed")["status"] == "failed"
    assert not _temp_cover(tmp_path, "buildfailed").exists()


def test_build_cancelled_after_download_removes_cover_temp(env, monkeypatch):
    tmp_path, _cover = env
    _build_job(env, "buildcancelled")

    def cancel_mid_build(files, meta, stage_path, *args, **kwargs):
        with open(stage_path, "wb") as fh:
            fh.write(b"finished encode")
        app_mod._update_job("buildcancelled", cancel_requested=True)
        return {"duration": 4.0, "size": 15}

    monkeypatch.setattr(app_mod.build_mod, "build_m4b", cancel_mid_build)
    app_mod._run_build("buildcancelled")
    assert app_mod.load_job("buildcancelled")["status"] == "cancelled"
    assert not _temp_cover(tmp_path, "buildcancelled").exists()


def test_remove_downloaded_cover_temp_only_exact_path(tmp_path):
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    mine = temp_dir / "job1-cover.jpg"
    other = temp_dir / "job2-cover.jpg"
    sibling = tmp_path / "cover.jpg"
    for path in (mine, other, sibling):
        path.write_bytes(b"x")
    app_mod._remove_downloaded_cover_temp(str(mine), "job1", str(temp_dir))
    assert not mine.exists()
    # Another job's temp and a source sibling are not ours to delete.
    app_mod._remove_downloaded_cover_temp(str(other), "job1", str(temp_dir))
    app_mod._remove_downloaded_cover_temp(str(sibling), "job1", str(temp_dir))
    assert other.exists() and sibling.exists()
    # Missing file / no path: quiet no-op.
    app_mod._remove_downloaded_cover_temp(str(mine), "job1", str(temp_dir))
    app_mod._remove_downloaded_cover_temp(None, "job1", str(temp_dir))
