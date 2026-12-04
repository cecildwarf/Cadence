"""Browse Refresh tidy-up: truly-empty folders are removed, the count
is reported, and anything holding anything is never touched.

'Empty' means literally nothing inside — not just 'no audio files'.
A folder holding only a cover, a notes file, or a subfolder stays.
The only exception is regenerable OS junk (.DS_Store, Thumbs.db,
desktop.ini), which does not count as contents. Direct children of
the browsed folder only; plain navigation (no tidy param) deletes
nothing.
"""
import os
import sys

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


def _browse(c, path, tidy=False):
    qs = {"path": str(path)}
    if tidy:
        qs["tidy"] = "1"
    resp = c.get("/api/browse", query_string=qs)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def test_refresh_removes_empty_folder_and_reports_count(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    empty = inbox / "Empty Book"
    empty.mkdir()
    book = inbox / "Real Book"
    book.mkdir()
    (book / "ch01.mp3").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"] == {"removed": ["Empty Book"], "count": 1}
    assert not empty.exists()
    assert book.exists()
    assert [e["name"] for e in body["entries"]] == ["Real Book"]


def test_navigation_without_tidy_removes_nothing(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    empty = inbox / "Empty Book"
    empty.mkdir()
    body = _browse(c, inbox)
    assert body["tidy"] == {"removed": [], "count": 0}
    assert empty.exists()
    assert [e["name"] for e in body["entries"]] == ["Empty Book"]


def test_folder_with_audio_file_is_kept(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Has Audio"
    book.mkdir()
    (book / "ch01.mp3").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert book.exists()


def test_folder_with_only_a_cover_is_kept(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Cover Only"
    book.mkdir()
    (book / "cover.jpg").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert book.exists()
    assert (book / "cover.jpg").exists()


def test_folder_with_a_subfolder_is_kept_and_nested_empty_untouched(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Has Subfolder"
    nested = book / "Disc 1"
    nested.mkdir(parents=True)
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert book.exists()
    assert nested.exists()


def test_folder_with_only_ds_store_is_removed(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    junk = inbox / "Junk Only"
    junk.mkdir()
    (junk / ".DS_Store").touch()
    (junk / "Thumbs.db").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"] == {"removed": ["Junk Only"], "count": 1}
    assert not junk.exists()


def test_browsed_folder_itself_is_never_removed(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    body = _browse(c, inbox, tidy=True)
    assert inbox.exists()
    assert body["tidy"]["count"] == 0


def test_inbox_and_output_roots_are_protected(client):
    c, tmp_path = client
    # Browse the parent of the inbox: the inbox and output dirs are
    # direct children, both empty, and must both survive.
    body = _browse(c, tmp_path, tidy=True)
    assert body["tidy"]["count"] == 0
    assert (tmp_path / "inbox").exists()
    assert (tmp_path / "out").exists()


def test_folder_with_a_live_job_is_skipped(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    empty = inbox / "Queued Book"
    empty.mkdir()
    app_mod.save_job({"id": "job1", "folder": str(empty),
                      "status": "queued", "created": "2026-12-04T00:00:00"})
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert empty.exists()


def test_count_reports_multiple_removed(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    for name in ("Empty A", "Empty B"):
        (inbox / name).mkdir()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"] == {"removed": ["Empty A", "Empty B"], "count": 2}


def test_tidy_report_is_a_quiet_status_line_not_a_banner():
    """Cecil's refinement: the report is a small muted status line,
    and when nothing was removed it says nothing at all."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    html = open(os.path.join(root, "templates/index.html"),
                encoding="utf-8").read()
    js = open(os.path.join(root, "static/app.js"), encoding="utf-8").read()
    # A plain <p> with the small muted hint style, next to Refresh —
    # no banner, modal, or card for the report.
    assert '<p id="browse-tidy" class="hint" role="status"></p>' in html
    assert "No empty folders found" not in js
    # Zero removed clears the line; only a non-zero count writes text.
    assert 'tidyMsg.textContent = (tidy && n > 0)' in js
