"""Batch results redesign: summary first, approval unmistakable.

The results page leads with a counts-only summary (fixed breakdown
by change kind, needs-approval breakdown by reason kind, already
fine as a count), then the Needs your approval list — the only
thing on the page that asks for a tap, one short card per item
with big Approve fix / Skip buttons right on it. Failed applies
are flagged with their reason and no buttons (the file is left
as it was); fixed per-book detail hides behind a Show details
toggle. The summary is computed server-side from the same lists
the tab renders and persisted in the scan state, so a refresh
after completion restores it.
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
              artist_sort="auto", genre="", album_sort=None):
    """Tone .m4b with real tags (+ chapters when given)."""
    from mutagen.mp4 import MP4
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta_path = path + ".ffmeta"
    build_mod.write_ffmetadata(
        chapters or [], meta_path,
        metadata={"title": title, "artist": author,
                  "album_artist": author, "date": year})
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
    folder (flagged: folder holds 2 audiobooks, needs approval).
    The pair cannot be told apart — both carry the title tag
    "Queste" with no part numbers — so they stay flagged."""
    flyte = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / \
        "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(flyte, "Flyte", "Angie Sage", year="2013")
    queste = tmp_path / "out" / "Angie Sage" / "Mixed" / "Queste.m4b"
    _make_m4b(queste, "Queste", "Angie Sage", year="2013")
    syren = tmp_path / "out" / "Angie Sage" / "Mixed" / "Syren.m4b"
    _make_m4b(syren, "Queste", "Angie Sage", year="2013")
    return flyte, queste, syren


# --- Summary counts ------------------------------------------------------

def test_problem_reason_kinds():
    assert batch_mod.problem_reason_kinds(
        "Folder holds 2 audiobooks") == ["multi_file_folder"]
    assert batch_mod.problem_reason_kinds(
        "Shares a folder with 5 other audiobooks (.m4b) — "
        "moving this book needs your yes") == ["multi_file_folder"]
    assert batch_mod.problem_reason_kinds(
        "Shares a folder with 1 other audiobook (.m4b) — "
        "moving this book needs your yes · Already in Plex") == \
        ["multi_file_folder", "destination_exists"]
    assert batch_mod.problem_reason_kinds(
        "Folder holds 1 audiobook (.m4b) — the others have "
        "moved out since the scan") == ["multi_file_folder"]
    assert batch_mod.problem_reason_kinds(
        "Already in Plex") == ["destination_exists"]
    assert batch_mod.problem_reason_kinds(
        "Destination folder already holds an audiobook") == \
        ["destination_occupied"]
    assert batch_mod.problem_reason_kinds(
        "Folder holds 2 audiobooks · Already in Plex") == \
        ["multi_file_folder", "destination_exists"]
    assert batch_mod.problem_reason_kinds("Something strange") == []


def test_summarize_results_breakdown():
    applied = [
        {"applied": ["title", "albumsort"]},
        {"applied": ["author", "move"]},
        {"applied": ["genre", "title"]},
        {"applied": ["album", "move"]},
    ]
    problems = [
        {"reason": "Folder holds 2 audiobooks", "can_approve": True},
        {"reason": "Folder holds 3 audiobooks · Already in Plex",
         "can_approve": True},
        {"reason": "Already in Plex", "can_approve": True},
        {"reason": "Destination folder already holds an audiobook",
         "can_approve": True},
        {"reason": "Apply failed: Title rewrite changed the duration "
                   "(410.5s -> 249.0s) — refusing to trust "
                   "/app/data/temp/batch-retitle-x.m4b",
         "can_approve": False, "failed": True},
        {"reason": batch_mod._DAMAGED_PLAIN,
         "technical_detail": "Unreadable: not an m4b",
         "can_approve": False, "failed": True},
    ]
    summary = batch_mod.summarize_results(applied, problems, 5,
                                          scanned=11)
    assert summary == {
        "scanned": 11,
        "fixed": {"total": 4, "title": 2, "album": 1, "author": 1,
                  "albumsort": 1, "genre": 1, "move": 2},
        "needs_approval": {"total": 4, "multi_file_folder": 2,
                           "destination_exists": 2,
                           "destination_occupied": 1, "other": 0},
        "failed": 2,
        "already_fine": 5,
    }


def test_summarize_results_unknown_reason_is_other():
    problems = [{"reason": "Changed since scan.", "can_approve": True}]
    summary = batch_mod.summarize_results([], problems, 0, scanned=1)
    assert summary["needs_approval"] == {
        "total": 1, "multi_file_folder": 0, "destination_exists": 0,
        "destination_occupied": 0, "other": 1}
    assert summary["failed"] == 0


# --- Failures are flagged, not actionable --------------------------------

def test_failed_apply_flagged_not_approvable(tmp_path, monkeypatch):
    out = tmp_path / "out"
    temp = tmp_path / "temp"
    out.mkdir(parents=True)
    temp.mkdir(parents=True)
    book = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / \
        "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "Flyte", "Angie Sage", year="2013")

    def _fail_apply(row, output_dir, temp_dir, **kw):
        return {"path": row.get("path") or "", "ok": False,
                "reason": "Apply failed: Title rewrite changed the "
                          "duration (410.5s -> 249.0s) — refusing to "
                          "trust /app/data/temp/batch-retitle-x.m4b"}

    monkeypatch.setattr(batch_mod, "apply_row", _fail_apply)
    result = batch_mod.run_scan(str(out), str(temp),
                                lookup_fn=lambda *a: None,
                                categories=[])
    assert result["applied"] == []
    assert len(result["problems"]) == 1
    problem = result["problems"][0]
    assert problem["can_approve"] is False
    assert problem["failed"] is True
    assert "410.5s -> 249.0s" in problem["reason"]
    assert book.is_file()  # the file is left exactly as it was
    assert result["summary"]["failed"] == 1
    assert result["summary"]["needs_approval"]["total"] == 0
    assert result["summary"]["fixed"]["total"] == 0


def test_summary_persisted_and_restored(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    _mixed_library(tmp_path)

    def _fail_apply(row, output_dir, temp_dir, **kw):
        return {"path": row.get("path") or "", "ok": False,
                "reason": "Apply failed: boom"}

    monkeypatch.setattr(batch_mod, "apply_row", _fail_apply)
    data = _scan(c)
    assert data["status"] == "done"
    summary = data["summary"]
    assert summary["scanned"] == 3
    assert summary["fixed"]["total"] == 0
    assert summary["already_fine"] == 0
    assert summary["needs_approval"]["total"] == 2
    assert summary["needs_approval"]["multi_file_folder"] == 2
    assert summary["failed"] == 1
    failed = [p for p in data["problems"] if p.get("failed")]
    actionable = [p for p in data["problems"] if p.get("can_approve")]
    assert len(failed) == 1 and len(actionable) == 2
    assert failed[0]["can_approve"] is False
    assert all(not p.get("failed") for p in actionable)
    # A refresh (fresh status read) restores the same summary
    # and the same failure flags.
    again = c.get("/api/batch-update/status").get_json()
    assert again["status"] == "done"
    assert again["summary"] == summary
    assert [p for p in again["problems"] if p.get("failed")][0] \
        ["reason"] == "Apply failed: boom"


def test_old_state_backfilled_with_summary(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    _mixed_library(tmp_path)
    data = _scan(c)
    assert data["summary"]["fixed"]["total"] == 1
    # A state saved before the summary existed (old build):
    # strip it from the file on disk.
    state_path = tmp_path / "data" / "batch_scan.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "summary" in state
    del state["summary"]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    restored = c.get("/api/batch-update/status").get_json()
    assert restored["status"] == "done"
    assert restored["summary"]["fixed"]["total"] == 1
    assert restored["summary"]["needs_approval"]["total"] == 2
    assert restored["summary"]["needs_approval"][
        "multi_file_folder"] == 2
    assert restored["summary"]["failed"] == 0
    assert restored["summary"]["already_fine"] == 0
    # The backfill is persisted, not recomputed on every read.
    assert "summary" in json.loads(
        state_path.read_text(encoding="utf-8"))


# --- Frontend: summary first, approval unmistakable ----------------------

def test_frontend_redesign():
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(base, "static", "app.js"),
              encoding="utf-8").read()
    html = open(os.path.join(base, "templates", "index.html"),
                encoding="utf-8").read()
    css = open(os.path.join(base, "static", "style.css"),
               encoding="utf-8").read()
    # Summary first, above the approval list.
    assert 'id="batch-summary"' in html
    assert html.index('id="batch-summary"') < \
        html.index('id="batch-problems-list"')
    # Unmistakable approval heading.
    assert "Needs your approval" in html
    assert 'id="batch-problems-count"' in html
    # Fixed detail collapsed by default, behind a toggle.
    assert 'id="batch-applied-toggle"' in html
    assert 'class="clean hidden" id="batch-applied-list"' in html
    assert "Show fixed details" in js
    assert "batchSetAppliedDetails" in js
    # Failures get their own flagged section, no buttons.
    assert 'id="batch-failed-heading"' in html
    assert 'id="batch-failed-list"' in html
    assert "Couldn't fix" in html
    assert "Couldn't fix:" in js
    # Big, plainly labeled buttons on every approval card, and
    # nowhere else in the batch results: exactly one approve and
    # one skip button template, and the failed section renders
    # no buttons at all (the Health check tab has its own
    # approve button elsewhere in the file).
    assert js.count("<button class='approve-btn' "
                    "data-approve='1'>✓ Approve fix</button>") == 1
    assert js.count("<button class='skip-btn' "
                    "data-deny='1'>✕ Skip</button>") == 1
    assert "Don't approve" not in js
    failed_block = js[js.index("failed.forEach"):]
    failed_block = failed_block[:failed_block.index("renderSplits")]
    assert "data-approve" not in failed_block
    assert "data-deny" not in failed_block
    assert "<button" not in failed_block
    assert "approve-btn" in js and "skip-btn" in js
    assert "approval-card" in js
    # Visually distinct: the only solid-green button, big
    # side-by-side pair at the top of the card.
    assert "button.approve-btn" in css
    assert "button.skip-btn" in css
    assert ".approval-actions" in css
    assert ".approval-card" in css
    # The summary renders counts per group with breakdowns.
    assert "batchSummaryHtml" in js
    assert "titles got the [N] prefix" in js
    assert "authors normalized" in js
    assert "folders corrected" in js
    assert "sort fields set" in js
    assert "genre tags set" in js
    assert "multi-file folder" in js
    assert "Already fine: " in js
