"""Batch tab confusions: live folder counts, plain Approve scope,
and a summary that agrees with the heading.

The multi-file reason is a scan-time snapshot — the card must
recount the folder right now (naming the unit, audiobook)
instead of showing a stale number, and must say plainly when
the other books have moved out since the scan. The persisted
scan record stays scan-time truth; only the served payload
carries the fresh count.
Every approval card states that Approve touches only that book.
The summary's Needs your approval line shows the live remaining
count against the scan-time total, recomputed from the live
problems list after every approve/skip.
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import batch_update as batch_mod
import build as build_mod
import cadence_logging as flog


def _make_m4b(path, title, author, year="", seconds=4, chapters=None,
              artist_sort="auto", genre="", album_sort=None, album=None):
    """Tone .m4b with real tags (+ chapters when given)."""
    from mutagen.mp4 import MP4
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta_path = path + ".ffmeta"
    build_mod.write_ffmetadata(
        chapters or [], meta_path,
        metadata={"title": title, "artist": author,
                  "album_artist": author, "date": year,
                  "album": album or ""})
    import subprocess
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-i", meta_path, "-map", "0:a",
                    "-map_metadata", "1", "-map_chapters", "1",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)
    os.remove(meta_path)
    sort = None
    if artist_sort is not None and author:
        if artist_sort == "auto":
            sort = batch_mod.author_sort_name(
                batch_mod.canonical_author(author))
        else:
            sort = artist_sort
    if sort or genre or album_sort:
        audio = MP4(path)
        if sort:
            audio["soaa"] = [sort]
        if genre:
            audio["©gen"] = [genre]
        if album_sort:
            audio["soal"] = [album_sort]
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
    """Poll the status endpoint until the scan finishes."""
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


def _mixed_library(tmp_path):
    """One book with a small title fix, plus two books sharing one
    folder that cannot be told apart — both carry the title tag
    "Queste" with no part numbers, so the folder is ambiguous
    and both stay flagged (shares a folder with 1 other
    audiobook, plus the ambiguity explanation)."""
    flyte = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / \
        "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(flyte, "Flyte", "Angie Sage", year="2013")
    queste = tmp_path / "out" / "Angie Sage" / "Mixed" / "Queste.m4b"
    _make_m4b(queste, "Queste", "Angie Sage", year="2013")
    syren = tmp_path / "out" / "Angie Sage" / "Mixed" / "Syren.m4b"
    _make_m4b(syren, "Queste", "Angie Sage", year="2013")
    return flyte, queste, syren


# --- Reason wording ------------------------------------------------------

def test_folder_reason_wording():
    assert batch_mod._folder_reason(6) == \
        "Shares a folder with 5 other audiobooks — " \
        "moving this book needs your yes"
    assert batch_mod._folder_reason(2) == \
        "Shares a folder with 1 other audiobook — " \
        "moving this book needs your yes"
    assert batch_mod._folder_reason(1) == \
        "Folder holds 1 audiobook — the others have " \
        "moved out since the scan"


def test_problem_reason_kinds_new_wording():
    assert batch_mod.problem_reason_kinds(
        "Shares a folder with 5 other audiobooks — "
        "moving this book needs your yes") == ["multi_file_folder"]
    assert batch_mod.problem_reason_kinds(
        "Shares a folder with 1 other audiobook — "
        "moving this book needs your yes · Already in Plex") == \
        ["multi_file_folder", "destination_exists"]
    # The count-1 wording still counts as multi-file: the gate
    # was raised at scan time and approval is still required.
    assert batch_mod.problem_reason_kinds(
        "Folder holds 1 audiobook — the others have "
        "moved out since the scan") == ["multi_file_folder"]


# --- Live recount ----------------------------------------------------------

def test_refresh_problem_folder_counts(tmp_path):
    folder = tmp_path / "Mixed"
    folder.mkdir(parents=True)
    a = folder / "a.m4b"
    b = folder / "b.m4b"
    a.write_bytes(b"")
    b.write_bytes(b"")
    # An .mp3 in the folder counts as an audiobook too; other
    # file types do not.
    c = folder / "c.mp3"
    c.write_bytes(b"")
    (folder / "notes.txt").write_text("x")
    problems = [
        {"path": str(a),
         "reason": "Folder holds 2 audiobooks",
         "flag_reason": "Folder holds 2 audiobooks",
         "can_approve": True, "folder_file_count": 2},
        {"path": str(b),
         "reason": "Folder holds 2 audiobooks · Already in Plex",
         "flag_reason": "Folder holds 2 audiobooks · Already in Plex",
         "can_approve": True, "folder_file_count": 2},
        {"path": str(a), "reason": "Already in Plex",
         "flag_reason": "Already in Plex",
         "can_approve": True, "folder_file_count": 2},
        {"path": str(a), "reason": "Apply failed: boom",
         "flag_reason": "Apply failed: boom",
         "can_approve": False, "failed": True,
         "folder_file_count": 2},
    ]
    batch_mod.refresh_problem_folder_counts(problems)
    assert problems[0]["reason"] == \
        "Shares a folder with 2 other audiobooks — " \
        "moving this book needs your yes"
    assert problems[0]["flag_reason"] == problems[0]["reason"]
    assert problems[0]["folder_file_count"] == 3
    # The other reason segment is kept exactly as scanned.
    assert problems[1]["reason"] == \
        "Shares a folder with 2 other audiobooks — " \
        "moving this book needs your yes · Already in Plex"
    assert problems[1]["folder_file_count"] == 3
    # No multi-file segment: untouched.
    assert problems[2]["reason"] == "Already in Plex"
    assert problems[2]["folder_file_count"] == 2
    # Not actionable: untouched.
    assert problems[3]["reason"] == "Apply failed: boom"
    assert problems[3]["folder_file_count"] == 2
    # One book moves out: the folder is down to this file and
    # the .mp3.
    b.unlink()
    batch_mod.refresh_problem_folder_counts(problems)
    assert problems[0]["reason"] == \
        "Shares a folder with 1 other audiobook — " \
        "moving this book needs your yes"
    assert problems[0]["folder_file_count"] == 2
    assert problems[1]["reason"] == \
        "Shares a folder with 1 other audiobook — " \
        "moving this book needs your yes · Already in Plex"
    # This file moves out too: one audiobook (the .mp3) is left.
    a.unlink()
    batch_mod.refresh_problem_folder_counts(problems)
    assert problems[0]["reason"] == \
        "Folder holds 1 audiobook — the others have " \
        "moved out since the scan"
    assert problems[0]["folder_file_count"] == 1
    # Folder holds no audiobook at all: the scan-time reason
    # stands — approve re-validates the file.
    c.unlink()
    batch_mod.refresh_problem_folder_counts(problems)
    assert problems[0]["reason"] == \
        "Folder holds 1 audiobook — the others have " \
        "moved out since the scan"
    assert problems[0]["folder_file_count"] == 1


# --- reason_kinds on problems ---------------------------------------------

def test_run_scan_problems_carry_reason_kinds(tmp_path):
    out = tmp_path / "out"
    temp = tmp_path / "temp"
    out.mkdir(parents=True)
    temp.mkdir(parents=True)
    _mixed_library(tmp_path)
    result = batch_mod.run_scan(str(out), str(temp),
                                lookup_fn=lambda *a: None,
                                categories=[])
    problems = result["problems"]
    assert len(problems) == 2
    for problem in problems:
        assert problem["can_approve"] is True
        assert problem["reason_kinds"] == ["multi_file_folder"]
        assert problem["reason_kinds"] == \
            batch_mod.problem_reason_kinds(problem["flag_reason"])
        assert "Shares a folder with 1 other audiobook" \
            in problem["reason"]
        # The reason also says WHY the folder cannot be decided.
        assert "Can't tell if these are separate books or parts " \
            "of one book — same title, no part numbers" \
            in problem["reason"]
    assert result["summary"]["needs_approval"]["total"] == 2
    assert result["summary"]["needs_approval"]["multi_file_folder"] == 2


def test_run_scan_two_reason_problem_carries_both_kinds(tmp_path):
    out = tmp_path / "out"
    temp = tmp_path / "temp"
    mixed = out / "Test Author" / "Mixed"
    mixed.mkdir(parents=True)
    temp.mkdir(parents=True)
    alpha = mixed / "Alpha [Test Series 1].m4b"
    _make_m4b(alpha, "Alpha", "Test Author", year="2020",
              album="Alpha")
    # Beta carries Alpha's title tag and the same series hint,
    # so the folder cannot be told apart (same identity, no
    # part numbers) — the multi-file reason stays alongside
    # the destination gate below.
    beta = mixed / "Beta [Test Series 1].m4b"
    _make_m4b(beta, "Alpha", "Test Author", year="2020", album="Beta")
    # Learn Alpha's destination from a read-only pass, then put
    # a finished book there so the move would overwrite it.
    collected = batch_mod.scan_output_dir(
        str(out), lookup_fn=lambda *a: None, categories=[])
    alpha_proposal = next(
        p for p in collected["proposals"] if p["path"] == str(alpha))
    destination = alpha_proposal["destination"]
    assert destination
    _make_m4b(destination, "[1] Alpha", "Test Author", year="2020",
              album="[1] Alpha", album_sort="Test Series - 01")
    result = batch_mod.run_scan(str(out), str(temp),
                                lookup_fn=lambda *a: None,
                                categories=[])
    problem = next(p for p in result["problems"]
                   if p["path"] == str(alpha))
    assert problem["can_approve"] is True
    assert problem["reason_kinds"] == [
        "multi_file_folder", "destination_exists"]
    assert "Shares a folder with 1 other audiobook" \
        in problem["reason"]
    assert "Already in Plex" in problem["reason"]
    # The double-count is by design: one problem, two kinds.
    needs = result["summary"]["needs_approval"]
    assert needs["multi_file_folder"] >= 1
    assert needs["destination_exists"] >= 1


# --- Served state: live counts, persisted record untouched ----------------

def test_status_serves_live_folder_count(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    _, queste, syren = _mixed_library(tmp_path)
    _scan(c)
    # A third audiobook lands in the folder after the scan.
    extra = tmp_path / "out" / "Angie Sage" / "Mixed" / "Extra.m4b"
    extra.write_bytes(b"")
    data = c.get("/api/batch-update/status").get_json()
    assert data["status"] == "done"
    served = next(p for p in data["problems"]
                  if p["path"] == str(syren))
    assert served["reason"] == \
        "Shares a folder with 2 other audiobooks — " \
        "moving this book needs your yes · Can't tell if these " \
        "are separate books or parts of one book — same title, " \
        "no part numbers"
    assert served["folder_file_count"] == 3
    # The file on disk still holds the scan-time count.
    state_path = tmp_path / "data" / "batch_scan.json"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    kept = next(p for p in persisted["problems"]
                if p["path"] == str(syren))
    assert kept["reason"] == \
        "Shares a folder with 1 other audiobook — " \
        "moving this book needs your yes · Can't tell if these " \
        "are separate books or parts of one book — same title, " \
        "no part numbers"
    assert kept["folder_file_count"] == 2
    # The scan-time summary is untouched by the read.
    assert persisted["summary"]["needs_approval"]["total"] == 2


def test_status_moved_out_wording(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    _, queste, syren = _mixed_library(tmp_path)
    _scan(c)
    # One of the two books moves out of the folder after the scan.
    os.rename(str(queste),
              str(tmp_path / "out" / "Angie Sage" / "Queste.m4b"))
    data = c.get("/api/batch-update/status").get_json()
    assert data["status"] == "done"
    served = next(p for p in data["problems"]
                  if p["path"] == str(syren))
    assert served["reason"] == \
        "Folder holds 1 audiobook — the others have " \
        "moved out since the scan · Can't tell if these are " \
        "separate books or parts of one book — same title, " \
        "no part numbers"
    assert served["folder_file_count"] == 1
    # The persisted record still says what the scan saw.
    state_path = tmp_path / "data" / "batch_scan.json"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    kept = next(p for p in persisted["problems"]
                if p["path"] == str(syren))
    assert "Shares a folder with 1 other audiobook" \
        in kept["reason"]
    assert kept["folder_file_count"] == 2


# --- Frontend: card scope line, live summary ------------------------------

def test_frontend_live_summary_and_card():
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(base, "static", "app.js"),
              encoding="utf-8").read()
    # Every approval card states plainly what Approve does.
    assert "Approve moves and retags only this book. The other " \
        "books in this folder stay where they are." in js
    # Kinds come from the scan's reason_kinds, falling back to
    # matching the reason text for old states.
    assert "batchProblemKinds" in js
    assert "p.reason_kinds" in js
    assert 'reason.includes("Shares a folder with")' in js
    # The needs line is live remaining of the scan-time total.
    assert 'needLine += " of " + n.total' in js
    # Approve and skip drop the problem from the live list and
    # re-render the summary, so the summary and the heading
    # agree; the approve sends the card's own row, not a stale
    # index into a list a skip may have shortened.
    assert "batchProblems.splice" in js
    assert "batchRenderSummary()" in js
    assert "rows: [p]" in js
    assert "batchProblems[i]" not in js
