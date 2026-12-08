"""Batch scan survives a page refresh: background scan + persisted state.

POST /api/batch-update/scan starts the scan in a background thread
and returns immediately with status running; a second POST while
one runs returns the running status and starts nothing new. GET
/api/batch-update/status returns the current/last scan state
(persisted in ./data/batch_scan.json), so a fresh page load
restores the results — including problems awaiting approval, which
approve from the persisted rows. Progress counts advance while
the scan runs. A scan left "running" with no thread alive (server
restarted mid-scan) is reported failed, never left spinning.
"""
import json
import os
import sys
import threading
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


def _wait_status(c, want=("done", "failed"), timeout=60):
    """Poll GET /api/batch-update/status until it reaches a wanted
    terminal status (or the timeout expires)."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        res = c.get("/api/batch-update/status")
        assert res.status_code == 200
        last = res.get_json()
        assert last["ok"] is True
        if last["status"] in want:
            return last
        time.sleep(0.1)
    raise AssertionError(f"scan did not reach {want}: last={last}")


def _mixed_library(tmp_path):
    """One book with a small title fix, plus two books sharing one
    folder that cannot be told apart — both carry the title tag
    "Queste" with no part numbers, so the folder is ambiguous
    and both stay flagged (folder holds 2 audiobooks, needs
    approval)."""
    flyte = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / \
        "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(flyte, "Flyte", "Angie Sage", year="2013")
    queste = tmp_path / "out" / "Angie Sage" / "Mixed" / "Queste.m4b"
    _make_m4b(queste, "Queste", "Angie Sage", year="2013")
    syren = tmp_path / "out" / "Angie Sage" / "Mixed" / "Syren.m4b"
    _make_m4b(syren, "Queste", "Angie Sage", year="2013")
    return flyte, queste, syren


def _fake_result():
    return {"scanned": 0, "already_fine": 0, "applied": [],
            "problems": [], "fix_total": 0, "author_splits": [],
            "author_split_note": "", "series_list": []}


# --- Async contract ------------------------------------------------------

def test_scan_returns_running_then_done(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    _mixed_library(tmp_path)
    res = c.post("/api/batch-update/scan")
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    # Returns immediately — the scan is still running, not done.
    assert data["status"] == "running"
    assert data["already_running"] is False
    done = _wait_status(c)
    assert done["status"] == "done"
    assert done["scanned"] == 3
    assert len(done["applied"]) == 1
    assert done["applied"][0]["new_title"] == "[2] Flyte"
    assert len(done["problems"]) == 2
    assert done["already_fine"] == 0
    assert done["finished_at"]


def test_status_idle_before_any_scan(client):
    c, tmp_path = client
    res = c.get("/api/batch-update/status")
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["status"] == "idle"
    assert data["applied"] == []
    assert data["problems"] == []
    assert data["series_list"] == []


def test_double_scan_guard(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    calls: list = []
    started = threading.Event()
    release = threading.Event()

    def fake_run_scan(*args, **kwargs):
        calls.append(1)
        started.set()
        assert release.wait(timeout=30)
        return _fake_result()

    monkeypatch.setattr(batch_mod, "run_scan", fake_run_scan)
    res = c.post("/api/batch-update/scan")
    assert res.status_code == 200
    assert res.get_json()["status"] == "running"
    assert started.wait(timeout=10)
    # Second POST while one runs: running status, nothing new started.
    res2 = c.post("/api/batch-update/scan")
    assert res2.status_code == 200
    data2 = res2.get_json()
    assert data2["status"] == "running"
    assert data2["already_running"] is True
    assert len(calls) == 1
    release.set()
    done = _wait_status(c)
    assert done["status"] == "done"
    assert len(calls) == 1


def test_progress_advances_while_running(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    monkeypatch.setattr(app_mod, "_BATCH_SCAN_PROGRESS_SAVE_INTERVAL", 0)
    started = threading.Event()
    release = threading.Event()

    def fake_run_scan(*args, **kwargs):
        progress = kwargs["progress_fn"]
        started.set()
        progress(1, 3, "scanning")
        time.sleep(0.3)
        progress(2, 3, "scanning")
        time.sleep(0.3)
        progress(3, 3, "applying")
        assert release.wait(timeout=30)
        return _fake_result()

    monkeypatch.setattr(batch_mod, "run_scan", fake_run_scan)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    assert started.wait(timeout=10)
    seen: list[int] = []
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = c.get("/api/batch-update/status").get_json()
        if data["status"] != "running":
            break
        seen.append(data.get("progress_scanned") or 0)
        time.sleep(0.05)
    release.set()
    done = _wait_status(c)
    assert done["status"] == "done"
    # The poller saw the count climb while the scan ran.
    assert seen, "no progress polls observed a running scan"
    assert max(seen) > min(seen), f"progress never advanced: {seen}"


def test_failed_scan_then_guard_releases(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)

    def exploding(*args, **kwargs):
        raise RuntimeError("boom in the scan")

    with monkeypatch.context() as mp:
        mp.setattr(batch_mod, "run_scan", exploding)
        res = c.post("/api/batch-update/scan")
        assert res.get_json()["status"] == "running"
        failed = _wait_status(c, want=("failed",))
        assert failed["status"] == "failed"
        assert "boom" in (failed["error"] or "")
    # The guard released: a fresh scan starts and finishes.
    _mixed_library(tmp_path)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    done = _wait_status(c)
    assert done["status"] == "done"
    assert done["scanned"] == 3


def test_stale_running_state_recovers(client):
    c, tmp_path = client
    # A scan left "running" with no thread alive (server restarted
    # mid-scan) must not wedge the tab forever.
    app_mod._batch_scan_active = False
    state = app_mod._batch_scan_default_state()
    state.update({"status": "running", "stage": "scanning",
                  "started_at": "2026-12-04T00:00:00+00:00",
                  "progress_scanned": 2, "progress_total": 5})
    app_mod._save_batch_scan_state(state)
    res = c.get("/api/batch-update/status")
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "failed"
    assert "interrupted" in (data["error"] or "").lower()
    # And a fresh scan can start after the recovery (the out dir
    # is empty here, so it finishes at once with nothing scanned).
    res2 = c.post("/api/batch-update/scan")
    assert res2.status_code == 200
    assert res2.get_json()["status"] == "running"
    done = _wait_status(c)
    assert done["status"] == "done"
    assert done["scanned"] == 0


# --- Refresh survival ----------------------------------------------------

def test_results_survive_refresh(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    flyte, queste, syren = _mixed_library(tmp_path)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    _wait_status(c)
    # A fresh client = a fresh page load after refresh.
    fresh = app_mod.app.test_client()
    data = fresh.get("/api/batch-update/status").get_json()
    assert data["status"] == "done"
    assert data["scanned"] == 3
    assert len(data["applied"]) == 1
    assert data["applied"][0]["new_title"] == "[2] Flyte"
    assert len(data["problems"]) == 2
    assert len(data["series_list"]) == 1
    assert data["series_list"][0]["series"] == "Septimus Heap"
    assert data["series_list"][0]["books"][0]["title"] == "Flyte"
    # The state is really on disk, not just in memory.
    on_disk = json.load(open(tmp_path / "data" / "batch_scan.json",
                             encoding="utf-8"))
    assert on_disk["status"] == "done"
    assert on_disk["scanned"] == 3
    assert len(on_disk["problems"]) == 2
    assert len(on_disk["series_list"]) == 1


def test_approve_from_persisted_problems(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    flyte, queste, syren = _mixed_library(tmp_path)
    c.post("/api/batch-update/scan")
    _wait_status(c)
    # Refresh, then approve straight from the persisted problems.
    fresh = app_mod.app.test_client()
    data = fresh.get("/api/batch-update/status").get_json()
    assert data["status"] == "done"
    problem = next(p for p in data["problems"] if p["can_approve"])
    assert problem["title"] in ("Queste", "Syren")
    res = fresh.post("/api/batch-update/approve",
                     json={"rows": [problem]})
    assert res.status_code == 200
    rdata = res.get_json()
    assert rdata["ok"] is True
    assert len(rdata["applied"]) == 1
    assert rdata["skipped"] == []
    # The approved fix really landed on the file.
    target = problem["destination"]
    assert target and os.path.isfile(target)
    assert build_mod.probe_format_tags(target)["title"] == \
        problem["title"]


def test_frontend_restores_from_status():
    js = open(os.path.join(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))),
        "static", "app.js"), encoding="utf-8").read()
    assert "loadBatchStatus" in js
    assert "/api/batch-update/status" in js
    assert "renderBatchResults" in js
    assert "class='spinner'" in js or 'class="spinner"' in js
    css = open(os.path.join(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))),
        "static", "style.css"), encoding="utf-8").read()
    assert ".spinner" in css
    assert "@keyframes spin" in css


# --- Live summary counts -------------------------------------------------

def test_run_scan_reports_live_counts(tmp_path):
    # run_scan itself reports the counts: once when collection
    # finishes (already_fine known, nothing applied yet), then
    # after every proposal is applied or flagged.
    out = tmp_path / "out"
    out.mkdir(parents=True)
    (tmp_path / "temp").mkdir(parents=True)
    _mixed_library(tmp_path)
    calls: list = []
    result = batch_mod.run_scan(
        str(out), str(tmp_path / "temp"),
        lookup_fn=lambda *a: None,
        counts_fn=lambda a, p, f, t, r: calls.append((a, p, f, t, r)))
    assert result["scanned"] == 3
    assert len(result["applied"]) == 1
    assert len(result["problems"]) == 2
    assert result["already_fine"] == 0
    assert result["fix_total"] == 1
    # Remaining starts at the fixable total (1: only Flyte is
    # auto-fixable; Queste/Syren need approval) and hits 0 once
    # the single fix is applied; flagging the two problems does
    # not move it.
    assert calls[0] == (0, 0, 0, 1, 1)
    assert (1, 0, 0, 1, 0) in calls
    assert (1, 1, 0, 1, 0) in calls
    assert calls[-1] == (1, 2, 0, 1, 0)
    assert all(c[2] == 0 for c in calls)


def test_live_counts_advance_while_running(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    monkeypatch.setattr(app_mod, "_BATCH_SCAN_PROGRESS_SAVE_INTERVAL", 0)
    started = threading.Event()
    release = threading.Event()

    def fake_run_scan(*args, **kwargs):
        progress = kwargs["progress_fn"]
        counts = kwargs["counts_fn"]
        started.set()
        progress(1, 3, "scanning")
        time.sleep(0.25)
        progress(2, 3, "scanning")
        counts(0, 0, 1)
        time.sleep(0.25)
        progress(3, 3, "applying")
        counts(1, 0, 1)
        time.sleep(0.25)
        counts(1, 1, 1)
        assert release.wait(timeout=30)
        return _fake_result()

    monkeypatch.setattr(batch_mod, "run_scan", fake_run_scan)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    assert started.wait(timeout=10)
    seen_applied, seen_problems, seen_fine = [], [], []
    lists_empty_while_counted = False
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = c.get("/api/batch-update/status").get_json()
        if data["status"] != "running":
            break
        seen_applied.append(data.get("progress_applied") or 0)
        seen_problems.append(data.get("progress_problems") or 0)
        seen_fine.append(data.get("progress_already_fine") or 0)
        if (data.get("progress_applied") or 0) > 0 and \
                data.get("applied") == [] and data.get("problems") == []:
            lists_empty_while_counted = True
        time.sleep(0.05)
    release.set()
    done = _wait_status(c)
    assert done["status"] == "done"
    assert max(seen_applied) == 1, \
        f"applied count never advanced: {seen_applied}"
    assert max(seen_problems) == 1, \
        f"problems count never advanced: {seen_problems}"
    assert max(seen_fine) == 1, \
        f"already-fine count never advanced: {seen_fine}"
    assert lists_empty_while_counted, \
        "detail lists were never observed empty while counts were live"


def test_final_counts_match_results(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    _mixed_library(tmp_path)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    done = _wait_status(c)
    assert done["status"] == "done"
    assert done["progress_applied"] == len(done["applied"]) == 1
    assert done["progress_problems"] == len(done["problems"]) == 2
    assert done["progress_already_fine"] == done["already_fine"] == 0
    on_disk = json.load(open(tmp_path / "data" / "batch_scan.json",
                             encoding="utf-8"))
    assert on_disk["progress_applied"] == 1
    assert on_disk["progress_problems"] == 2
    assert on_disk["progress_already_fine"] == 0


def test_live_counts_survive_refresh(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    monkeypatch.setattr(app_mod, "_BATCH_SCAN_PROGRESS_SAVE_INTERVAL", 0)
    started = threading.Event()
    release = threading.Event()

    def fake_run_scan(*args, **kwargs):
        counts = kwargs["counts_fn"]
        started.set()
        counts(1, 1, 2)
        assert release.wait(timeout=30)
        return _fake_result()

    monkeypatch.setattr(batch_mod, "run_scan", fake_run_scan)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    assert started.wait(timeout=10)
    deadline = time.monotonic() + 10
    live = None
    while time.monotonic() < deadline:
        live = c.get("/api/batch-update/status").get_json()
        if live["status"] == "running" and \
                live.get("progress_applied") == 1:
            break
        time.sleep(0.05)
    assert live is not None and live["status"] == "running"
    assert live["progress_applied"] == 1
    assert live["progress_problems"] == 1
    assert live["progress_already_fine"] == 2
    # A refresh mid-scan restores the live counts — and the
    # detail lists are still empty, not half-rendered.
    fresh = app_mod.app.test_client()
    data = fresh.get("/api/batch-update/status").get_json()
    assert data["status"] == "running"
    assert data["progress_applied"] == 1
    assert data["progress_problems"] == 1
    assert data["progress_already_fine"] == 2
    assert data["applied"] == []
    assert data["problems"] == []
    on_disk = json.load(open(tmp_path / "data" / "batch_scan.json",
                             encoding="utf-8"))
    assert on_disk["progress_applied"] == 1
    assert on_disk["progress_problems"] == 1
    assert on_disk["progress_already_fine"] == 2
    release.set()
    done = _wait_status(c)
    assert done["status"] == "done"


def test_frontend_shows_live_counts():
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(base, "static", "app.js"),
              encoding="utf-8").read()
    html = open(os.path.join(base, "templates", "index.html"),
                encoding="utf-8").read()
    css = open(os.path.join(base, "static", "style.css"),
               encoding="utf-8").read()
    # Count spans beside the Fixed / Needs your approval headings.
    assert 'id="batch-applied-count"' in html
    assert 'id="batch-problems-count"' in html
    assert "h3 .count" in css
    # The running poller updates the heading counts + summary
    # from the persisted progress_* fields.
    assert "batchSetHeadingCounts" in js
    assert "batchShowRunning" in js
    assert "progress_applied" in js
    assert "progress_problems" in js
    assert "progress_already_fine" in js
    # Completion sets the heading counts from the final results,
    # so a refresh after completion matches the lists — the
    # problems count is the actionable (needs-approval) count,
    # not every flagged problem.
    assert "batchSetHeadingCounts(applied.length, actionable.length)" in js

# --- Fix countdown -------------------------------------------------------

def test_fix_remaining_advances_while_applying(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    monkeypatch.setattr(app_mod, "_BATCH_SCAN_PROGRESS_SAVE_INTERVAL", 0)
    started = threading.Event()
    release = threading.Event()

    def fake_run_scan(*args, **kwargs):
        progress = kwargs["progress_fn"]
        counts = kwargs["counts_fn"]
        started.set()
        progress(1, 3, "scanning")
        time.sleep(0.25)
        progress(3, 3, "applying")
        counts(0, 0, 1, 2, 2)
        time.sleep(0.25)
        counts(1, 0, 1, 2, 1)
        time.sleep(0.25)
        counts(2, 0, 1, 2, 0)
        assert release.wait(timeout=30)
        return _fake_result()

    monkeypatch.setattr(batch_mod, "run_scan", fake_run_scan)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    assert started.wait(timeout=10)
    seen_total, seen_remaining = [], []
    lists_empty_while_counting = False
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = c.get("/api/batch-update/status").get_json()
        if data["status"] != "running":
            break
        seen_total.append(data.get("progress_fix_total") or 0)
        seen_remaining.append(data.get("progress_fix_remaining") or 0)
        if (data.get("progress_fix_total") or 0) == 2 and \
                data.get("applied") == [] and data.get("problems") == []:
            lists_empty_while_counting = True
        time.sleep(0.05)
    release.set()
    done = _wait_status(c)
    assert done["status"] == "done"
    assert max(seen_total) == 2, \
        f"fix total never observed: {seen_total}"
    assert 2 in seen_remaining and 1 in seen_remaining, \
        f"remaining never counted down: {seen_remaining}"
    assert lists_empty_while_counting, \
        "detail lists were never observed empty while remaining counted down"


def test_fix_remaining_survives_refresh(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    monkeypatch.setattr(app_mod, "_BATCH_SCAN_PROGRESS_SAVE_INTERVAL", 0)
    started = threading.Event()
    release = threading.Event()

    def fake_run_scan(*args, **kwargs):
        progress = kwargs["progress_fn"]
        counts = kwargs["counts_fn"]
        started.set()
        progress(3, 3, "applying")
        counts(1, 0, 2, 3, 2)
        assert release.wait(timeout=30)
        return _fake_result()

    monkeypatch.setattr(batch_mod, "run_scan", fake_run_scan)
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    assert started.wait(timeout=10)
    deadline = time.monotonic() + 10
    live = None
    while time.monotonic() < deadline:
        live = c.get("/api/batch-update/status").get_json()
        if live["status"] == "running" and \
                live.get("progress_fix_remaining") == 2:
            break
        time.sleep(0.05)
    assert live is not None and live["status"] == "running"
    assert live["stage"] == "applying"
    assert live["progress_fix_total"] == 3
    assert live["progress_fix_remaining"] == 2
    # A refresh mid-apply restores the remaining count — and the
    # detail lists are still empty, not half-rendered.
    fresh = app_mod.app.test_client()
    data = fresh.get("/api/batch-update/status").get_json()
    assert data["status"] == "running"
    assert data["stage"] == "applying"
    assert data["progress_fix_total"] == 3
    assert data["progress_fix_remaining"] == 2
    assert data["applied"] == []
    assert data["problems"] == []
    on_disk = json.load(open(tmp_path / "data" / "batch_scan.json",
                             encoding="utf-8"))
    assert on_disk["progress_fix_total"] == 3
    assert on_disk["progress_fix_remaining"] == 2
    release.set()
    done = _wait_status(c)
    assert done["status"] == "done"


def test_no_countdown_when_nothing_to_fix(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    # Empty Plex folder: nothing scanned, nothing to fix.
    res = c.post("/api/batch-update/scan")
    assert res.get_json()["status"] == "running"
    done = _wait_status(c)
    assert done["status"] == "done"
    assert done["scanned"] == 0
    assert done["progress_fix_total"] == 0
    assert done["progress_fix_remaining"] == 0
    on_disk = json.load(open(tmp_path / "data" / "batch_scan.json",
                             encoding="utf-8"))
    assert on_disk["progress_fix_total"] == 0
    assert on_disk["progress_fix_remaining"] == 0


def test_frontend_shows_fix_remaining():
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(base, "static", "app.js"),
              encoding="utf-8").read()
    # Countdown helper + persisted fields drive the display.
    assert "batchFixRemaining" in js
    assert "progress_fix_total" in js
    assert "progress_fix_remaining" in js
    # Button countdown ("23 left") and status-line countdown
    # ("23 of 49 remaining"); no countdown when total is 0.
    assert '"Applying fixes… " + fix.remaining + " left"' in js
    assert '" of " + fix.total' in js
    assert '" remaining"' in js
    # The running summary uses the countdown; the scanning stage
    # display is unchanged.
    assert "batchRunningSummary" in js
    assert '"Scanning… " + (data.progress_scanned || 0) + " book(s)"' in js
