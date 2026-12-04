"""Cross-device move: the finished file must land in Plex even
when the temp dir and the Plex library are on different disks.

Regression for Fyre (2026-12-03, job 223950958513): ffmpeg exited 0,
the duration check passed, and the job then FAILED at the last step
with [Errno 18] Invalid cross-device link — os.replace() cannot move
a file between filesystems, and the temp output lives on the app's
data disk while Plex lives on another disk. The same Errno 18 hit
Magic Tree House on Dec 2. The fix is build.move_file(): fast
os.replace on one filesystem, copy + size-verify + delete on EXDEV.

The real cross-device tests put the temp dir on /dev/shm (tmpfs)
while the outputs live under pytest's tmp_path (/tmp, a different
tmpfs mount) — so os.replace genuinely raises EXDEV, no mocking.
"""
import errno
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import build as build_mod
import cadence_logging as flog
import health as health_mod
import metadata as meta_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHM = "/dev/shm"


def _shm_dir(name: str) -> str:
    """A scratch dir on /dev/shm — a different filesystem from /tmp."""
    path = os.path.join(SHM, f"cadence-xdev-{name}")
    os.makedirs(path, exist_ok=True)
    return path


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


# --- move_file unit behaviour -------------------------------------------

def test_move_file_same_filesystem_is_fast_and_complete(tmp_path):
    src = tmp_path / "a.m4b"
    src.write_bytes(b"x" * 1000)
    dest = tmp_path / "b.m4b"
    build_mod.move_file(str(src), str(dest))
    assert dest.read_bytes() == b"x" * 1000
    assert not src.exists()


def test_move_file_falls_back_on_exdev(tmp_path, monkeypatch):
    src = tmp_path / "a.m4b"
    data = os.urandom(5000)
    src.write_bytes(data)
    dest = tmp_path / "b.m4b"
    real_replace = os.replace

    def _exdev(s, d):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(build_mod.os, "replace", _exdev)
    build_mod.move_file(str(src), str(dest))
    assert dest.read_bytes() == data
    assert not src.exists()
    monkeypatch.setattr(build_mod.os, "replace", real_replace)


def test_move_file_keeps_source_when_copy_is_short(tmp_path, monkeypatch):
    src = tmp_path / "a.m4b"
    src.write_bytes(b"y" * 4000)
    dest = tmp_path / "b.m4b"

    def _short_copy(s, d):
        with open(d, "wb") as fh:
            fh.write(b"y" * 10)

    monkeypatch.setattr(build_mod.os, "replace",
                        lambda s, d: (_ for _ in ()).throw(
                            OSError(errno.EXDEV, "Invalid cross-device link")))
    monkeypatch.setattr(build_mod.shutil, "copy2", _short_copy)
    with pytest.raises(OSError):
        build_mod.move_file(str(src), str(dest))
    assert src.read_bytes() == b"y" * 4000
    assert not dest.exists()


def test_move_file_reraises_non_exdev_errors(tmp_path, monkeypatch):
    src = tmp_path / "a.m4b"
    src.write_bytes(b"z" * 100)
    dest = tmp_path / "b.m4b"
    monkeypatch.setattr(build_mod.os, "replace",
                        lambda s, d: (_ for _ in ()).throw(
                            OSError(errno.EACCES, "Permission denied")))
    with pytest.raises(OSError) as excinfo:
        build_mod.move_file(str(src), str(dest))
    assert excinfo.value.errno == errno.EACCES
    assert src.exists()
    assert not dest.exists()


# --- real cross-device moves (/dev/shm vs /tmp) --------------------------

def test_move_file_real_cross_device(tmp_path):
    shm = _shm_dir("helper")
    try:
        src = os.path.join(shm, "a.m4b")
        with open(src, "wb") as fh:
            fh.write(os.urandom(100000))
        assert os.stat(src).st_dev != os.stat(str(tmp_path)).st_dev
        dest = str(tmp_path / "b.m4b")
        build_mod.move_file(src, dest)
        assert os.path.getsize(dest) == 100000
        assert not os.path.exists(src)
    finally:
        shutil.rmtree(shm, ignore_errors=True)


def test_build_m4b_real_cross_device(tmp_path):
    """The Fyre path, for real: temp dir on one disk, the placed
    output on another — no EXDEV failure, file lands complete."""
    shm = _shm_dir("build")
    try:
        assert os.stat(shm).st_dev != os.stat(str(tmp_path)).st_dev
        mp3 = str(tmp_path / "01.mp3")
        _tone_mp3(mp3, seconds=2)
        info = build_mod.probe(mp3)
        out = str(tmp_path / "out" / "Book.m4b")
        result = build_mod.build_m4b(
            [{"path": mp3, "duration": info["duration"],
              "codec": info["codec"], "sample_rate": info["sample_rate"],
              "chapter_title": "Chapter 1"}],
            {"title": "Book", "artist": "Author"}, out, shm)
        assert result["output_path"] == out
        assert os.path.getsize(out) == result["size"] > 0
        assert not os.path.exists(os.path.join(shm, "output.m4b"))
    finally:
        shutil.rmtree(shm, ignore_errors=True)


# --- single-file direct place, cross-device ------------------------------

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
    shm = _shm_dir("place")
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(data_dir / "settings.json"))
    app_mod.SETTINGS.update({
        "inbox_dir": str(inbox), "output_dir": str(out),
        "temp_dir": shm, "timezone": "UTC",
    })
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    yield app_mod.app.test_client(), tmp_path, shm
    shutil.rmtree(shm, ignore_errors=True)
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def test_single_file_direct_place_real_cross_device(client, monkeypatch):
    api, tmp, shm = client
    assert os.stat(shm).st_dev != os.stat(str(tmp)).st_dev
    cover = tmp / "cover.jpg"
    _cover_jpg(str(cover))
    book = tmp / "inbox" / "book.m4b"
    _complete_m4b(str(book), [{"title": "Prologue", "duration": 2.0},
                              {"title": "One", "duration": 2.0}], str(cover))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    resp = api.post("/api/jobs", json={"file": "book.m4b"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["route"] == "direct"
    job = data["job"]

    app_mod._place_direct(job["id"])
    job = app_mod.load_job(job["id"])
    assert job["status"] == "done", job.get("error")
    dest = tmp / "out" / "Ann Author" / "The Tagged Book" / "The Tagged Book (2020).m4b"
    assert dest.exists()
    assert os.path.getsize(dest) > 0
    assert not [f for f in os.listdir(shm) if f.endswith(".m4b")]


# --- no raw os.replace left at the move sites ----------------------------

def test_no_raw_os_replace_at_move_sites():
    """Every file-placement move must go through build.move_file —
    a bare os.replace anywhere else is the bug coming back."""
    for name in ("app.py",):
        src = open(os.path.join(ROOT, name)).read()
        assert "os.replace(" not in src, f"{name} still calls os.replace directly"
    build_src = open(os.path.join(ROOT, "build.py")).read()
    assert build_src.count("os.replace(") == 1, (
        "build.py must call os.replace exactly once — inside move_file")
