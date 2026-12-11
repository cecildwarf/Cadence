"""Browse Refresh tidy-up: folders whose book is gone are removed,
the count is reported, and anything that could be content stays.

A folder is removed when nothing but book leftovers remains in it
— cover art, .nfo/.txt notes, playlists (TIDY_LEFTOVER_EXTS) plus
regenerable OS junk — recursively, bottom-up, so an author folder
whose book folders all emptied cleans up in the same pass. A
folder holding audio at any depth, or any non-leftover file, is
never touched. Plain navigation (no tidy param) deletes nothing.
"""
import os
import subprocess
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
    leftover = inbox / "Leftover Book"
    leftover.mkdir()
    (leftover / "cover.jpg").touch()
    body = _browse(c, inbox)
    assert body["tidy"] == {"removed": [], "count": 0}
    assert empty.exists()
    assert leftover.exists()
    assert [e["name"] for e in body["entries"]] == \
        ["Empty Book", "Leftover Book"]


def test_folder_with_audio_file_is_kept(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Has Audio"
    book.mkdir()
    (book / "ch01.mp3").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert book.exists()


def test_folder_with_audio_at_depth_is_kept(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    disc = inbox / "Has Audio Deep" / "Disc 1"
    disc.mkdir(parents=True)
    (disc / "ch01.mp3").touch()
    (inbox / "Has Audio Deep" / "cover.jpg").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert (disc / "ch01.mp3").exists()
    assert (inbox / "Has Audio Deep" / "cover.jpg").exists()


def test_folder_with_only_a_cover_is_removed(client):
    """FLIPPED 2026-12-11 (Cecil): this used to assert a cover-only
    folder is kept — the old 'literally empty only' rule. A cover
    with no audio is exactly the processed-book leftover he wants
    Refresh to clean up, so the folder now goes, cover and all."""
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Cover Only"
    book.mkdir()
    (book / "cover.jpg").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"] == {"removed": ["Cover Only"], "count": 1}
    assert not book.exists()


def test_leftover_only_folder_removed_and_leftovers_logged(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "01. Horus Rising"
    book.mkdir()
    for name in ("cover.jpg", "book.nfo", "notes.txt"):
        (book / name).touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"] == {"removed": ["01. Horus Rising"], "count": 1}
    assert not book.exists()
    log_text = (tmp_path / "data" / "logs" / "app.log") \
        .read_text(encoding="utf-8")
    for name in ("cover.jpg", "book.nfo", "notes.txt"):
        assert name in log_text


@pytest.mark.parametrize("keeper", ["book.pdf", "book.epub", "book.zip",
                                    "book.srt", "book.aax", "book.xyz"])
def test_folder_with_a_keeper_file_is_kept(client, keeper):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Keeper Book"
    book.mkdir()
    (book / "cover.jpg").touch()
    (book / keeper).touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert book.exists()
    assert (book / "cover.jpg").exists()
    assert (book / keeper).exists()


def test_nested_empty_folders_removed_bottom_up(client):
    """REWRITTEN 2026-12-11: this used to assert a folder with an
    empty subfolder is kept untouched (the old no-recursion rule).
    Tidy now recurses bottom-up, so both go in one Refresh."""
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    nested = inbox / "Has Subfolder" / "Disc 1"
    nested.mkdir(parents=True)
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["removed"] == [
        os.path.join("Has Subfolder", "Disc 1"), "Has Subfolder"]
    assert body["tidy"]["count"] == 2
    assert not (inbox / "Has Subfolder").exists()


def test_author_folder_cleans_up_when_book_folders_empty(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    author = inbox / "Dan Abnett"
    (author / "01. Horus Rising").mkdir(parents=True)
    book_two = author / "02. False Gods"
    book_two.mkdir()
    (book_two / "cover.jpg").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["removed"] == [
        os.path.join("Dan Abnett", "01. Horus Rising"),
        os.path.join("Dan Abnett", "02. False Gods"),
        "Dan Abnett",
    ]
    assert body["tidy"]["count"] == 3
    assert not author.exists()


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
    # direct children, both empty, and must both survive. The app
    # data dir (logs, jobs, settings) sits there too and must not
    # be reached into either.
    body = _browse(c, tmp_path, tidy=True)
    assert body["tidy"]["count"] == 0
    assert (tmp_path / "inbox").exists()
    assert (tmp_path / "out").exists()
    assert (tmp_path / "data" / "logs" / "app.log").exists()


def test_protected_root_nested_under_browsed_folder_not_entered(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    # Processed and Review default to folders inside the inbox;
    # tidy browsing the inbox must never reach into them.
    (inbox / "Processed" / "Empty Sub").mkdir(parents=True)
    (inbox / "Review" / "Empty Sub").mkdir(parents=True)
    (inbox / "Empty Book").mkdir()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"] == {"removed": ["Empty Book"], "count": 1}
    assert (inbox / "Processed" / "Empty Sub").exists()
    assert (inbox / "Review" / "Empty Sub").exists()


def test_ancestor_of_protected_root_is_kept(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    processed = inbox / "Archive" / "Processed"
    (processed / "Empty Sub").mkdir(parents=True)
    (inbox / "Archive" / "Empty Book").mkdir()
    app_mod.SETTINGS["processed_dir"] = str(processed)
    body = _browse(c, inbox, tidy=True)
    # The empty sibling cleans up; Archive itself survives because
    # it contains the Processed root, which is never entered.
    assert body["tidy"]["removed"] == [
        os.path.join("Archive", "Empty Book")]
    assert (inbox / "Archive").exists()
    assert (processed / "Empty Sub").exists()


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


def test_inside_and_ancestor_of_live_job_folder_are_kept(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Author" / "Queued Book"
    (book / "Disc 1").mkdir(parents=True)
    (inbox / "Empty Sibling").mkdir()
    app_mod.save_job({"id": "job1", "folder": str(book),
                      "status": "building",
                      "created": "2026-12-04T00:00:00"})
    body = _browse(c, inbox, tidy=True)
    # Only the unrelated empty folder goes: the job's folder, the
    # empty folder inside it, and its Author ancestor all survive.
    assert body["tidy"] == {"removed": ["Empty Sibling"], "count": 1}
    assert (book / "Disc 1").exists()
    assert (inbox / "Author").exists()


def test_symlinks_and_hidden_folders_are_protected(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, inbox / "Linked Empty")
    (inbox / ".hidden").mkdir()
    (inbox / "Author" / ".hidden").mkdir(parents=True)
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert os.path.islink(inbox / "Linked Empty")
    assert elsewhere.exists()
    assert (inbox / ".hidden").exists()
    assert (inbox / "Author" / ".hidden").exists()


def test_opus_folder_counted_as_audio_and_kept(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Percy Jackson"
    book.mkdir()
    (book / "Lightning Thief.opus").touch()
    body = _browse(c, inbox, tidy=True)
    assert body["tidy"]["count"] == 0
    assert book.exists()
    entry = [e for e in body["entries"] if e["name"] == "Percy Jackson"][0]
    assert entry["audio_files"] == 1


def test_opus_folder_is_found_by_the_build_scan(client):
    """The inbox build collects inputs with the same AUDIO_EXTS the
    Browse count uses, so an .opus folder queued from Browse is
    actually found and probed, not silently ignored."""
    _c, tmp_path = client
    book = tmp_path / "inbox" / "Opus Book"
    book.mkdir()
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=2",
                    "-c:a", "libopus", "-b:a", "96k",
                    str(book / "ch01.opus")],
                   check=True, timeout=120)
    files = app_mod.scan_folder(str(book), "job-opus")
    assert [f["name"] for f in files] == ["ch01.opus"]
    assert files[0]["codec"] == "opus"


def test_other_files_count_explains_surviving_folder(client):
    c, tmp_path = client
    inbox = tmp_path / "inbox"
    book = inbox / "Keeper Book"
    book.mkdir()
    (book / "cover.jpg").touch()
    (book / "book.pdf").touch()
    junk = inbox / "Junk Only"
    junk.mkdir()
    (junk / ".DS_Store").touch()
    body = _browse(c, inbox)
    entries = {e["name"]: e for e in body["entries"]}
    assert entries["Keeper Book"]["audio_files"] == 0
    assert entries["Keeper Book"]["other_files"] == 2
    # OS junk is not content and does not count as "other".
    assert entries["Junk Only"]["other_files"] == 0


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
    # A surviving 0-audio folder explains itself with an other-files
    # count, shown only in that case.
    assert "e.audio_files === 0 && e.other_files > 0" in js
    assert '" other file(s)"' in js
