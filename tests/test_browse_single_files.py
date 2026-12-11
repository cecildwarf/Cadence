"""Browse: loose single files first, standing out from the folders.

Cecil processes the single files before the folder books, and
hunting for them interleaved alphabetically among the folder
cards was the friction. /api/browse now returns loose files
first, folders after — a stable partition, so alphabetical
order within each group (and a folders-only or files-only
listing) is exactly as before. The Browse tab puts a small
heading over each group and gives file cards an accent class
plus a "Single file" pill; folder cards are unchanged.

The folder picker is a separate consumer with its own endpoint
(/api/folders, subfolders only) — it never sees /api/browse
entries, so none of this can leak into it.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    return open(os.path.join(ROOT, rel)).read()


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


def _browse(c, path):
    resp = c.get("/api/browse", query_string={"path": str(path)})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def _folder(inbox, name):
    book = inbox / name
    book.mkdir()
    (book / "ch01.mp3").touch()
    return book


def test_mixed_listing_returns_single_files_first(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    # Alphabetically interleaved on purpose: folder, file, folder,
    # file — the old order. Files must come first (alphabetical
    # among themselves), then the folders (alphabetical).
    _folder(inbox, "10. Tales of Heresy")
    (inbox / "100 Poems Every Child.m4b").touch()
    _folder(inbox, "11 The Grim Grotto")
    (inbox / "Zebra Tales.m4b").touch()
    body = _browse(c, inbox)
    assert [(e["type"], e["name"]) for e in body["entries"]] == [
        ("file", "100 Poems Every Child.m4b"),
        ("file", "Zebra Tales.m4b"),
        ("folder", "10. Tales of Heresy"),
        ("folder", "11 The Grim Grotto"),
    ]
    assert body["audio_files"] == 2


def test_folders_only_listing_unchanged(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    _folder(inbox, "Beta Book")
    _folder(inbox, "Alpha Book")
    body = _browse(c, inbox)
    assert [e["name"] for e in body["entries"]] == ["Alpha Book", "Beta Book"]
    assert all(e["type"] == "folder" for e in body["entries"])


def test_files_only_listing_unchanged(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    (inbox / "Beta.m4b").touch()
    (inbox / "Alpha.m4b").touch()
    body = _browse(c, inbox)
    assert [e["name"] for e in body["entries"]] == ["Alpha.m4b", "Beta.m4b"]
    assert all(e["type"] == "file" for e in body["entries"])


def test_picker_endpoint_still_folders_only(client):
    # The folder picker consumes /api/folders, never /api/browse —
    # loose files must not appear in it, before or after the
    # files-first change.
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    _folder(inbox, "A Book")
    (inbox / "Loose.m4b").touch()
    resp = c.get("/api/folders", query_string={"path": str(inbox)})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert [e["name"] for e in resp.get_json()["entries"]] == ["A Book"]


def test_browse_headings_rendered_conditionally():
    js = _read("static/app.js")
    browse = js[js.index("async function loadBrowse"):
                js.index('$("browse-up")')]
    # Headings exist, labelled with counts, and only when at
    # least one loose file is present.
    assert '"Single files (" + fileCount + ")"' in browse
    assert '"Folders (" + folderCount + ")"' in browse
    assert "fileCount > 0" in browse
    assert "browse-heading" in browse
    css = _read("static/style.css")
    assert "li.browse-heading" in css


def test_file_cards_stand_out_folder_cards_do_not():
    js = _read("static/app.js")
    browse = js[js.index("async function loadBrowse"):
                js.index('$("browse-up")')]
    # Accent class is applied to file cards only.
    assert 'e.type === "file" ? "entry entry-file" : "entry"' in browse
    folder_branch = browse[browse.index('if (e.type === "folder")'):
                           browse.index("} else {")]
    assert "entry-file" not in folder_branch
    assert "single-file" not in folder_branch
    # The pill rides on the file card, next to the name.
    file_branch = browse[browse.index("} else {"):]
    assert "badge single-file" in file_branch
    assert ">Single file</span>" in file_branch
    css = _read("static/style.css")
    assert "li.entry-file" in css
    assert "var(--accent)" in css[css.index("li.entry-file"):]
    assert ".badge.single-file" in css


def test_headings_and_accent_do_not_leak_into_picker():
    js = _read("static/app.js")
    picker = js[js.index("async function loadPicker"):
                js.index("function pickFolder")]
    assert "browse-heading" not in picker
    assert "entry-file" not in picker
    assert "Single files" not in picker
    assert "single-file" not in picker
