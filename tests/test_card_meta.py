"""Queue/job card readability: short meta line, short banners.

The card meta line used to print the raw ISO timestamp (with
microseconds and a +00:00 offset) plus the full multi-line output
path — unreadable on a phone card. It is now one short line:
"Dec 3, 3:02 PM · 208 file(s)". The full path still lives in the
job record (job detail / logs), just not on the card. The paused
and waiting banners no longer repeat the load numbers that the
"Server:" line at the top of the Queue tab already shows.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import backoff as backoff_mod
import cadence_logging as flog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    return open(os.path.join(ROOT, rel)).read()


def test_card_meta_is_short_date_and_file_count_only():
    js = _read("static/app.js")
    # Both card renderers (Queue tab, Jobs tab) use the shared helper.
    assert js.count("esc(cardMeta(j))") == 2
    # No raw ISO timestamp on a card any more.
    assert "esc(j.created" not in js
    # No full output path on a card any more.
    assert '" · " + esc(j.output_path)' not in js
    # The helper itself: short date + file count, nothing else.
    assert 'function cardMeta(j) { return fmtDate(j.created) + " · " + (j.files || []).length + " file(s)"; }' in js


def test_full_path_still_on_job_detail():
    # The path must still be findable somewhere sensible — the job
    # detail (Current book tab) shows it as the output destination.
    js = _read("static/app.js")
    assert '" · Output: " + esc(j.output_path)' in js


def test_paused_banner_is_short():
    js = _read("static/app.js")
    assert "Paused — server busy.</strong> Resumes automatically." in js
    # The old long form (load numbers + paused_reason on the card) is gone.
    assert "esc(j.paused_reason" not in js
    assert "Paused — server busy:</strong>" not in js


def test_wait_banner_is_short():
    js = _read("static/app.js")
    assert "function waitBanner(j)" in js
    assert "esc(j.wait_reason)" not in js  # never printed raw on a card
    # The doubled "Waiting: Waiting — ..." from the old banner is gone.
    assert '⏳ Waiting:</strong> " + esc(j.wait_reason)' not in js


def test_app_js_parses():
    # Regression test: loadReview once lost its forEach opener, which
    # made the whole file a syntax error (every tab dead). node
    # --check catches that class of breakage; the suite has no other
    # JS parser, so this is the guard.
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    result = subprocess.run([node, "--check", os.path.join(ROOT, "static/app.js")],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def _fmtdate_source() -> str:
    js = _read("static/app.js")
    m = re.search(r"function fmtDate\(iso\) \{.*?\n  \}", js, re.DOTALL)
    assert m, "fmtDate not found in static/app.js"
    return m.group(0)


def test_fmtdate_renders_short_form_in_configured_timezone():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    harness = ("let appTz = \"America/Denver\";\n" + _fmtdate_source()
               + "\nconsole.log(fmtDate(\"2026-12-03T22:02:46.993391+00:00\"));\n"
               + "console.log(fmtDate(\"2026-01-01T00:30:00+00:00\"));\n"
               + "console.log(fmtDate(\"\"));\n")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(harness)
        path = fh.name
    try:
        result = subprocess.run([node, path], capture_output=True, text=True, timeout=30)
    finally:
        os.unlink(path)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    # Fyre's queued timestamp: 22:02 UTC == 3:02 PM in Denver (MST).
    assert lines[0] == "Dec 3, 3:02 PM", lines
    # Day-boundary check: 00:30 UTC Jan 1 == 5:30 PM Dec 31 in Denver.
    assert lines[1] == "Dec 31, 5:30 PM", lines
    assert lines[2] == ""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(data_dir / "settings.json"))
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update({
        "inbox_dir": str(tmp_path / "inbox"), "output_dir": str(tmp_path / "out"),
        "processed_dir": "", "review_dir": "",
        "temp_dir": str(data_dir / "temp"), "bitrate": "96k",
        "audnexus_url": "https://api.audnex.us",
        "keep_originals": "processed", "timezone": "America/Denver",
        "backoff_enabled": False, "load_threshold_pct": 70,
        "quiet_grace_seconds": 120, "backoff_check_seconds": 30,
        "plex_url": "", "plex_token": "", "run_start": "", "run_end": "",
    })
    (tmp_path / "inbox").mkdir()
    (tmp_path / "out").mkdir()
    flog.init_logging(str(data_dir))
    flog.set_timezone("America/Denver")
    app_mod._backoff_state = backoff_mod.BackoffState()
    with app_mod._server_status_lock:
        app_mod._SERVER_STATUS.update({"busy": False, "reason": "", "quiet": True})
    yield app_mod.app.test_client(), tmp_path
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)
    app_mod._backoff_state = backoff_mod.BackoffState()


def test_queue_record_keeps_full_path_and_timestamp(client):
    # The card hides the path/timestamp, but the record must still
    # carry them — job detail and logs read them from here.
    c, tmp_path = client
    job = {"id": "job-card-1", "status": "building", "stage": "converting",
           "progress_pct": 90, "created": "2026-12-03T22:02:46.993391+00:00",
           "folder": str(tmp_path / "inbox"), "files": [f"f{i:03d}.mp3" for i in range(208)],
           "metadata": {"title": "Septimus Heap, Book Seven: Fyre"},
           "output_path": "/disks/FiveTer/Media/OrganizedAudiobooks/Angie Sage/Septimus Heap/2013 - Septimus Heap, Book Seven Fyre [Septimus Heap 7]/Septimus Heap, Book Seven Fyre (2013) [Septimus Heap 7].m4b",
           "paused": True, "paused_reason": "server load 3.0 on 4 core(s) (76% of capacity, limit 70%)",
           "wait_reason": "", "cancel_requested": False, "error": "", "cancelled_reason": ""}
    app_mod.save_job(job)
    res = c.get("/api/queue")
    assert res.status_code == 200
    data = json.loads(res.data)
    queued = [j for j in data["queue"] if j["id"] == "job-card-1"]
    assert len(queued) == 1
    kept = queued[0]
    assert kept["output_path"].endswith("[Septimus Heap 7].m4b")
    assert kept["created"] == "2026-12-03T22:02:46.993391+00:00"
    assert kept["paused"] is True
    # The full pause reason is still in the record (and the job log),
    # so the card can stay short without losing the detail.
    assert "76%" in (kept.get("paused_reason") or "")
