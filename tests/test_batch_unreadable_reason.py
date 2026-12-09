"""Batch update: unreadable files get plain words, not ffprobe dumps.

A file ffprobe cannot read (missing moov atom, truncated download,
...) used to dump its verbatim ffprobe stderr onto the "Couldn't
fix" card. The card now says what to do in plain words — the file
is damaged and needs re-downloading — and the raw ffprobe text
rides behind a "Show technical details" toggle (technical_detail)
and in the Logs. States saved before this change carry the dump
as the reason; the status endpoint splits those on read, so the
old cards read plainly without waiting for a re-scan.
"""
import json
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


# --- Plain wording ---------------------------------------------------------

def test_unreadable_m4b_gets_plain_reason_and_detail(client, monkeypatch):
    """A text file named .m4b (ffprobe: Invalid data) is a
    damaged-file card in plain words, with the raw ffprobe text
    behind the toggle — never as the card itself."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    good = out / "Ann Author" / "Good" / "Good.m4b"
    _make_m4b(good, "Good", "Ann Author", year="2020")
    bad = out / "Ann Author" / "Bad" / "Bad.m4b"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"this is not an m4b at all")
    data = _scan(c)
    assert data["scanned"] == 2
    assert data["applied"] == []
    assert data["already_fine"] == 1
    assert len(data["problems"]) == 1
    problem = data["problems"][0]
    assert problem["rel_path"] == "Ann Author/Bad/Bad.m4b"
    assert problem["can_approve"] is False
    assert problem["failed"] is True
    assert problem["reason"] == (
        "This file is damaged and can't be read. Re-download it "
        "from its source — retagging can't fix it.")
    assert "ffprobe" not in problem["reason"]
    assert "moov" not in problem["reason"]
    detail = problem.get("technical_detail") or ""
    assert detail.startswith("Unreadable: ffprobe failed for")
    assert "Invalid data found when processing input" in detail
    assert "Bad.m4b" in detail


def test_moov_error_gets_damaged_wording():
    """The exact Cecil signature (moov atom not found) maps to
    the damaged wording."""
    exc = Exception(
        "ffprobe failed for /x/Book.m4b (exit 1): "
        "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x123] moov atom not found "
        "/x/Book.m4b: Invalid data found when processing input")
    plain, raw = batch_mod.plain_unreadable_reason(exc)
    assert plain == batch_mod._DAMAGED_PLAIN
    assert "moov atom not found" in raw


def test_probe_timeout_gets_generic_wording(monkeypatch):
    """A probe timeout is not damage — the generic couldn't-read
    wording, with the raw text kept as the detail."""
    plain, raw = batch_mod.plain_unreadable_reason(
        build_mod.BuildError("ffprobe timed out after 120s probing /x/Slow.m4b"))
    assert plain == batch_mod._UNREADABLE_PLAIN
    assert "timed out" in raw


def test_os_error_gets_open_wording():
    plain, raw = batch_mod.plain_unreadable_reason(
        OSError("Permission denied"))
    assert plain == batch_mod._UNOPENABLE_PLAIN


def test_stubbed_timeout_end_to_end(client, monkeypatch):
    """A probe that times out mid-scan produces the generic
    wording on the card, detail behind the toggle."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    slow = out / "Ann Author" / "Slow" / "Slow.m4b"
    _make_m4b(slow, "Slow", "Ann Author", year="2020")
    real_probe = build_mod.probe

    def _flaky_probe(path, *args, **kwargs):
        if os.path.basename(path) == "Slow.m4b":
            raise build_mod.BuildError(
                f"ffprobe timed out after 120s probing {path}")
        return real_probe(path, *args, **kwargs)

    monkeypatch.setattr(build_mod, "probe", _flaky_probe)
    data = _scan(c)
    assert len(data["problems"]) == 1
    problem = data["problems"][0]
    assert problem["reason"] == batch_mod._UNREADABLE_PLAIN
    assert "timed out" in (problem.get("technical_detail") or "")


def test_detail_survives_status_reload(client, monkeypatch):
    """The technical detail is persisted with the row and still
    there on a later status read (not just in the scan response)."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    bad = out / "Ann Author" / "Bad" / "Bad.m4b"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"this is not an m4b at all")
    data = _scan(c)
    assert len(data["problems"]) == 1
    again = c.get("/api/batch-update/status").get_json()
    assert again["status"] == "done"
    assert len(again["problems"]) == 1
    problem = again["problems"][0]
    assert problem["reason"] == batch_mod._DAMAGED_PLAIN
    assert "Invalid data found when processing input" in (
        problem.get("technical_detail") or "")


# --- Legacy states ---------------------------------------------------------

def test_legacy_split_unit():
    """A saved row carrying the raw dump as its reason splits
    into plain reason + technical detail."""
    problem = {
        "reason": "Unreadable: ffprobe failed for /x/Book.m4b "
                  "(exit 1): moov atom not found",
        "can_approve": False, "failed": True,
    }
    batch_mod.split_legacy_unreadable_reason(problem)
    assert problem["reason"] == batch_mod._DAMAGED_PLAIN
    assert problem["technical_detail"].startswith(
        "Unreadable: ffprobe failed for")
    # Rows that already carry a detail, or whose reason is not a
    # probe dump, are left alone.
    untouched = {"reason": "Already in Plex", "can_approve": True}
    batch_mod.split_legacy_unreadable_reason(untouched)
    assert untouched["reason"] == "Already in Plex"
    assert "technical_detail" not in untouched


def test_legacy_state_splits_on_status_read(client, monkeypatch):
    """A state file saved before the plain wording (raw dump as
    the reason, no technical_detail) serves split cards on the
    next status read — and the file on disk is NOT rewritten."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    data_dir = tmp_path / "data"
    state_path = data_dir / "batch_scan.json"
    raw_reason = (
        "Unreadable: ffprobe failed for "
        "/disks/FiveTer/Media/OrganizedAudiobooks/Andrew Seiple/"
        "Big Trouble/Big Trouble - Small Medium, Book 1.m4b "
        "(exit 1): [mov,mp4,m4a,3gp,3g2,mj2 @ 0x123] moov atom "
        "not found")
    state = {
        "status": "done", "stage": None,
        "scanned": 1, "already_fine": 0, "applied": [],
        "problems": [{
            "path": "/disks/FiveTer/Media/OrganizedAudiobooks/"
                    "Andrew Seiple/Big Trouble/Big Trouble - Small "
                    "Medium, Book 1.m4b",
            "rel_path": "Andrew Seiple/Big Trouble/Big Trouble - "
                        "Small Medium, Book 1.m4b",
            "filename": "Big Trouble - Small Medium, Book 1.m4b",
            "author": "", "title": "Big Trouble - Small Medium, Book 1",
            "reason": raw_reason, "flag_reason": raw_reason,
            "can_approve": False, "failed": True,
            "reason_kinds": [],
        }],
        "summary": {"scanned": 1, "failed": 1},
        "author_splits": [], "series_list": [],
    }
    state_path.write_text(json.dumps(state))
    served = c.get("/api/batch-update/status").get_json()
    assert served["status"] == "done"
    assert len(served["problems"]) == 1
    problem = served["problems"][0]
    assert problem["reason"] == batch_mod._DAMAGED_PLAIN
    assert problem["technical_detail"] == raw_reason
    # The file on disk still holds the raw reason — the split
    # is served-only.
    on_disk = json.loads(state_path.read_text())
    assert on_disk["problems"][0]["reason"] == raw_reason
    assert "technical_detail" not in on_disk["problems"][0]


# --- Apply/combine probe failures ------------------------------------------

def test_apply_failure_with_probe_text_splits(client, monkeypatch):
    """A retag that fails because ffprobe cannot read the file
    anymore gets the plain wording + detail, not the dump."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Ann Author" / "Wrong" / "Book.m4b"
    _make_m4b(book, "Book", "Ann Author", year="2020")
    row = {
        "path": str(book), "current_title": "Book",
        "current_folder": "Ann Author/Wrong",
        "raw_author": "Ann Author", "current_genre": "",
        "current_album_sort": "", "current_album": "",
        "new_title": "[1] Book", "new_album": "[1] Book",
        "new_artist": None, "new_artist_sort": None,
        "new_genre": None, "new_album_sort": None,
        "destination": str(out / "Ann Author" / "Book" / "Book.m4b"),
        "series": "", "series_position": "",
    }

    def _broken_rewrite(*args, **kwargs):
        raise build_mod.BuildError(
            "ffprobe failed for /x/Book.m4b (exit 1): "
            "moov atom not found")

    monkeypatch.setattr(build_mod, "rewrite_title_tag", _broken_rewrite)
    result = batch_mod.apply_row(
        row, str(out), str(tmp_path / "data" / "temp"))
    assert result["ok"] is False
    assert result["reason"] == batch_mod._DAMAGED_PLAIN
    assert "moov atom not found" in (
        result.get("technical_detail") or "")
    # A failure without ffprobe text keeps its one-line reason
    # and gains no technical detail.
    monkeypatch.setattr(
        build_mod, "rewrite_title_tag",
        lambda *a, **k: (_ for _ in ()).throw(
            build_mod.BuildError("Title did not stick")))
    result = batch_mod.apply_row(
        row, str(out), str(tmp_path / "data" / "temp"))
    assert result["ok"] is False
    assert result["reason"].startswith("Apply failed:")
    assert "technical_detail" not in result
