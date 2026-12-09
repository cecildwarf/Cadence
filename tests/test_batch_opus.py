"""Batch update: .opus files scan and fix like .m4b.

Cecil: "Fix them like .m4b, even if they become .m4b." An .opus
audiobook is scanned, classified and fixed exactly like an .mp3:
a fix lands it as .m4b (stream copy — Opus stays Opus inside
the .m4b container, no re-encode), an .opus with nothing to fix
stays .opus, and .opus files count in folder counts and the
combine path.
"""
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import batch_update as batch_mod
import build as build_mod
import cadence_logging as flog


def _make_m4b(path, title, author, year="", seconds=4):
    """Tone .m4b with real tags."""
    from mutagen.mp4 import MP4
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta_path = path + ".ffmeta"
    build_mod.write_ffmetadata(
        [], meta_path,
        metadata={"title": title, "artist": author,
                  "album_artist": author, "date": year})
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-i", meta_path, "-map", "0:a",
                    "-map_metadata", "1",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)
    os.remove(meta_path)
    audio = MP4(path)
    audio["soaa"] = [batch_mod.author_sort_name(
        batch_mod.canonical_author(author))]
    audio.save()


def _make_opus(path, title, author, year="", seconds=4):
    """Tone .opus with real tags. ffmpeg writes Opus tags as
    Vorbis comments on the stream, not format tags — the scan
    must read them there (see probe_stream_tags). The artist
    sort rides along like _make_m4b's soaa, so a well-formed
    .opus is not flagged for a missing sort tag."""
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sort_name = batch_mod.author_sort_name(
        batch_mod.canonical_author(author))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "libopus", "-b:a", "96k",
                    "-metadata", f"title={title}",
                    "-metadata", f"artist={author}",
                    "-metadata", f"album_artist={author}",
                    "-metadata", f"artist_sort={sort_name}",
                    "-metadata", f"album={title}",
                    "-metadata", f"date={year}",
                    path], check=True, timeout=120)


def _lookup_none(monkeypatch):
    monkeypatch.setattr(app_mod, "_batch_lookup",
                        lambda title, author, duration: None)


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


def _wait_done(c, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = c.get("/api/batch-update/status")
        assert res.status_code == 200
        data = res.get_json()
        assert data["ok"] is True
        if data["status"] == "done":
            return data
        if data["status"] == "failed":
            raise AssertionError(f"scan failed: {data.get('error')}")
        time.sleep(0.2)
    raise AssertionError("scan did not finish")


def _scan(c):
    res = c.post("/api/batch-update/scan")
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["status"] in ("running", "done")
    return _wait_done(c)


# --- Scan + fix ------------------------------------------------------------

def test_opus_book_scanned_and_fixed_as_m4b(client, monkeypatch):
    """An .opus in a wrong folder is scanned and fixed, landing
    as .m4b with the right tags — Opus stays Opus, no re-encode."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    opus = out / "Rick Riordan" / "Wrong" / "Lightning Thief.opus"
    _make_opus(opus, "Lightning Thief", "Rick Riordan", year="2005")
    data = _scan(c)
    assert data["scanned"] == 1
    assert data["already_fine"] == 0
    assert len(data["applied"]) == 1
    applied = data["applied"][0]
    dest = out / "Rick Riordan" / "Lightning Thief" / "Lightning Thief.m4b"
    assert applied["destination"] == str(dest)
    assert dest.exists()
    assert not opus.exists()
    info = build_mod.probe(str(dest))
    assert info["duration"] > 0
    assert info["codec"] == "opus"
    tags = batch_mod._tags(str(dest))
    assert tags["title"] == "Lightning Thief"
    assert tags["album_artist"] == "Rick Riordan"


def test_opus_counts_in_folder_counts(client, monkeypatch):
    """A folder with 1 .m4b + 1 .opus of the SAME book (same
    title, same author, no part markers) is a 2-book folder:
    both are flagged as sharing it, nothing moved. If the .opus
    did not count, the folder would hold 1 book and the .m4b
    would auto-process instead."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    folder = out / "Mixed"
    _make_m4b(folder / "One A.m4b", "One", "Ann Author", year="2020")
    _make_opus(folder / "One B.opus", "One", "Ann Author", year="2020")
    data = _scan(c)
    assert data["scanned"] == 2
    assert data["applied"] == []
    assert len(data["problems"]) == 2
    for problem in data["problems"]:
        assert "Shares a folder with 1 other audiobook" in (
            problem.get("reason") or "")
    assert (folder / "One A.m4b").exists()
    assert (folder / "One B.opus").exists()


def test_mixed_opus_m4b_separate_books_auto_process(client, monkeypatch):
    """Two separate books — one .opus, one .m4b — in their own
    wrong folders both auto-process, no approval needed."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    _make_opus(out / "Rick Riordan" / "WrongA" / "Sea of Monsters.opus",
               "Sea of Monsters", "Rick Riordan", year="2006")
    _make_m4b(out / "Rick Riordan" / "WrongB" / "Titans Curse.m4b",
              "Titans Curse", "Rick Riordan", year="2007")
    data = _scan(c)
    assert data["scanned"] == 2
    assert len(data["applied"]) == 2
    assert data["problems"] == []
    assert (out / "Rick Riordan" / "Sea of Monsters"
            / "Sea of Monsters.m4b").exists()
    assert (out / "Rick Riordan" / "Titans Curse"
            / "Titans Curse.m4b").exists()


def test_opus_with_no_changes_stays_opus(client, monkeypatch):
    """An .opus that is already right is left alone — no
    conversion without a fix, same as .mp3."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    opus = out / "Rick Riordan" / "Lightning Thief" / "Lightning Thief.opus"
    _make_opus(opus, "Lightning Thief", "Rick Riordan", year="2005")
    data = _scan(c)
    assert data["scanned"] == 1
    assert data["already_fine"] == 1
    assert data["applied"] == []
    assert opus.exists()


def test_opus_parts_combine_into_m4b(client, monkeypatch):
    """Two .opus parts of one book combine into a single .m4b,
    the parts moving to Processed."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    processed = tmp_path / "processed"
    app_mod.SETTINGS["processed_dir"] = str(processed)
    folder = out / "Rick Riordan" / "Battle of the Labyrinth"
    _make_opus(folder / "Battle of the Labyrinth - Part 1.opus",
               "Battle of the Labyrinth", "Rick Riordan", year="2008")
    _make_opus(folder / "Battle of the Labyrinth - Part 2.opus",
               "Battle of the Labyrinth", "Rick Riordan", year="2008")
    data = _scan(c)
    assert data["scanned"] == 2
    assert len(data["applied"]) == 1
    applied = data["applied"][0]
    dest = (out / "Rick Riordan" / "Battle of the Labyrinth"
            / "Battle of the Labyrinth.m4b")
    assert applied["destination"] == str(dest)
    assert dest.exists()
    info = build_mod.probe(str(dest))
    assert info["duration"] > 7  # both 4s parts, minus the join
    assert info["codec"] == "opus"
    parts = sorted(p.name for p in processed.rglob("*.opus"))
    assert parts == ["Battle of the Labyrinth - Part 1.opus",
                     "Battle of the Labyrinth - Part 2.opus"]


def test_opus_stream_tags_read():
    """Opus tags live on stream tags (Vorbis comments), not
    format tags — _tags must still see them, or every .opus
    would read as no-title/no-author."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "Book.opus")
        _make_opus(path, "Stream Tags", "Ann Author", year="2020")
        assert build_mod.probe_format_tags(path) == {}
        tags = batch_mod._tags(path)
        assert tags["title"] == "Stream Tags"
        assert tags["album_artist"] == "Ann Author"
        assert tags["album"] == "Stream Tags"
        # ffprobe reports the Opus sort tag as "artist_sort",
        # not the MP4 atom name "sort_album_artist" — _tags must
        # accept it, or every .opus would be flagged for a
        # missing sort tag.
        assert tags["artist_sort"] == "Author, Ann"
