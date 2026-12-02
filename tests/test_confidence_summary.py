"""Confidence summary banner tests.

The green HIGH badge on a file is auto-sort's confidence that
the file sits in the right position. The banner above the file
list totals it (high / medium / low) so a 208-file list can be
trusted after a spot-check of the first few, and when anything
is unsure it names exactly those files. The banner itself is
rendered in JS from the per-file confidence fields, so these
tests pin the data it reads (the stored summary and the per-file
confidence/reason) plus the wiring that renders it.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog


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
    book = inbox / "Fyre"
    book.mkdir(parents=True)
    inbox.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True)
    for name in ("Fyre D01 T01.mp3", "Fyre D01 T02.mp3",
                 "Fyre Outro 03.mp3", "Fyre Bonus.mp3"):
        _tone_mp3(str(book / name))
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(data_dir / "settings.json"))
    app_mod.SETTINGS.update({
        "inbox_dir": str(inbox), "output_dir": str(out),
        "temp_dir": str(data_dir / "temp"), "timezone": "UTC",
    })
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    yield app_mod.app.test_client(), tmp_path
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def test_mixed_confidence_summary_counts(client):
    c, _tmp = client
    job = c.post("/api/jobs", json={"folder": "Fyre"}).get_json()["job"]
    summary = job["sort_summary"]
    assert summary["total"] == 4
    assert summary["high"] == 2   # D01 T01, D01 T02 — disc-track numbers
    assert summary["medium"] == 1  # "Fyre Outro 03" — trailing number only
    assert summary["low"] == 1     # "Fyre Bonus" — no number at all
    by_name = {f["name"]: f for f in job["files"]}
    assert by_name["Fyre D01 T01.mp3"]["confidence"] == "high"
    assert by_name["Fyre Outro 03.mp3"]["confidence"] == "medium"
    assert by_name["Fyre Bonus.mp3"]["confidence"] == "low"
    assert by_name["Fyre Bonus.mp3"]["reason"], \
        "unsure files must carry a reason for the banner to show"
    # The unsure file is flagged in the warnings too.
    assert any("Fyre Bonus" in w for w in job["warnings"])


def test_all_high_book_has_zero_unsure(client):
    c, tmp_path = client
    book = tmp_path / "inbox" / "Clean"
    book.mkdir(parents=True)
    for name in ("Clean D01 T01.mp3", "Clean D01 T02.mp3"):
        _tone_mp3(str(book / name))
    job = c.post("/api/jobs", json={"folder": "Clean"}).get_json()["job"]
    assert job["sort_summary"] == {
        "total": 2, "high": 2, "medium": 0, "low": 0,
        "numbered": 2, "unnumbered": 0, "duplicates": 0,
        "gaps": [], "discs_seen": [1],
    }


def test_confidence_summary_wiring_in_front_end():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    html = open(os.path.join(root, "templates", "index.html")).read()
    assert 'id="confidence-summary"' in html
    js = open(os.path.join(root, "static", "app.js")).read()
    assert "renderConfidenceSummary" in js
    assert "Order confidence:" in js
    assert "Spot-check the first few" in js
    assert "Check these" in js
