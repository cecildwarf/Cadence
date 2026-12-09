"""Batch update tab tests — one-button scan model.

POST /api/batch-update/scan starts the scan in a background thread
and returns immediately with status running; the caller polls
GET /api/batch-update/status until it is done (that is what _scan
does here — the endpoint no longer returns the results itself).
One scan applies the small fixes itself (title prefix, folder
layout); problems are listed with their reason and only apply
after an explicit Approve. A folder whose books cannot be told
apart (same title, no part numbers) and any destructive move
(overwriting a file that is already there) always need
approval; a folder holding clearly separate books, or parts of
one book, is handled by the scan itself — separate books are
fixed one by one, parts are combined into one audiobook.
Tag fixes are stream-copy retags (no re-encode, duration
unchanged, chapters kept); folder fixes are cross-device-safe
moves that never delete folders.
"""
import hashlib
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


def _make_m4b(path, title, author, year="", seconds=4, chapters=None,
              artist_sort="auto", genre="", album_sort=None, album=None):
    """Tone .m4b with real tags (+ chapters when given).

    artist_sort: "auto" (default) writes the correct Album Artist
    Sort for the author, so fixtures are author-clean unless a
    test wants a wrong/missing sort tag; an explicit string
    writes that; None writes no sort tag. genre writes a Genre
    tag when given. album_sort writes an ALBUMSORT tag when
    given. album writes an Album tag when given (None writes
    none — the file then has no album tag at all). (All sort
    atoms go through mutagen — ffmpeg cannot write them.)
    """
    from mutagen.mp4 import MP4
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta_path = path + ".ffmeta"
    build_mod.write_ffmetadata(
        chapters or [], meta_path,
        metadata={"title": title, "artist": author,
                  "album_artist": author, "date": year,
                  "album": album})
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


def _chapters():
    return [{"title": "Chapter 1", "duration": 2},
            {"title": "Chapter 2", "duration": 2}]


def _hash(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def _lookup_none(monkeypatch):
    monkeypatch.setattr(app_mod, "_batch_lookup",
                        lambda title, author, duration: None)


def _lookup_series(monkeypatch, series="Septimus Heap", position="2",
                   year="2013", author="Angie Sage"):
    def fake(title, author, duration):
        return {"series": series, "series_position": position,
                "year": year, "author": author}
    monkeypatch.setattr(app_mod, "_batch_lookup", fake)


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
    """Poll the status endpoint until the scan finishes (the scan
    runs in a background thread — POST only starts it)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = c.get("/api/batch-update/status")
        assert res.status_code == 200
        data = res.get_json()
        assert data["ok"] is True
        if data["status"] == "done":
            return data
        if data["status"] == "failed":
            raise AssertionError(
                f"scan failed: {data.get('error')}")
        time.sleep(0.2)
    raise AssertionError("scan did not finish")


def _scan(c):
    res = c.post("/api/batch-update/scan")
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["status"] in ("running", "done")
    return _wait_done(c)


def _scan_json(c, payload):
    res = c.post("/api/batch-update/scan", json=payload)
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["status"] in ("running", "done")
    return _wait_done(c)


def _approve(c, rows):
    res = c.post("/api/batch-update/approve", json={"rows": rows})
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    return data


# --- Auto-applied small fixes --------------------------------------------

def test_correct_book_already_fine(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Fyre [Septimus Heap 7]" / "Fyre (2013) [Septimus Heap 7].m4b"
    _make_m4b(book, "[7] Fyre", "Angie Sage", year="2013",
              album_sort="Septimus Heap - 07", album="[7] Fyre")
    data = _scan(c)
    assert data["scanned"] == 1
    assert data["applied"] == []
    assert data["problems"] == []
    assert data["already_fine"] == 1


def test_small_title_fix_auto_applies(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "Flyte", "Angie Sage", year="2013")
    before = _hash(book)
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["title", "album", "albumsort"]
    assert data["applied"][0]["new_title"] == "[2] Flyte"
    assert data["applied"][0]["new_album"] == "[2] Flyte"
    assert data["applied"][0]["new_album_sort"] == "Septimus Heap - 02"
    assert data["problems"] == []
    assert _hash(book) != before  # the scan itself fixed it
    assert build_mod.probe_format_tags(str(book))["title"] == "[2] Flyte"
    assert build_mod.probe_format_tags(str(book))["album"] == "[2] Flyte"
    assert build_mod.probe_format_tags(str(book))["sort_album"] == \
        "Septimus Heap - 02"
    # A second scan finds nothing left to do.
    again = _scan(c)
    assert again["applied"] == []
    assert again["already_fine"] == 1


def test_small_folder_fix_auto_applies_and_leaves_folder(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Flyte" / \
        "Flyte [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["album", "albumsort", "move"]
    assert data["applied"][0]["new_album_sort"] == "Septimus Heap - 02"
    assert data["problems"] == []
    dest = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte [Septimus Heap 2].m4b"
    assert dest.is_file()
    assert not book.exists()
    assert build_mod.probe_format_tags(str(dest))["sort_album"] == \
        "Septimus Heap - 02"
    assert book.parent.is_dir()  # never deleted, even left empty
    assert list(book.parent.iterdir()) == []


def test_no_series_found_leaves_title_alone(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020")
    data = _scan(c)
    assert data["applied"] == []
    assert data["problems"] == []
    assert data["already_fine"] == 1


def test_embedded_position_wins_over_folder_hint(client, monkeypatch):
    # The file's own tag is the authority for its position when it
    # carries one — a "[3]" tag beats a "[Septimus Heap 7]" folder.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 7]" / "Flyte.m4b"
    _make_m4b(book, "[3] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert len(data["applied"]) == 1
    row = data["applied"][0]
    assert row["applied"] == ["album", "albumsort", "move"]
    assert row["series_position"] == "3"
    assert row["series_source"] == "embedded"
    assert row["new_album_sort"] == "Septimus Heap - 03"
    assert row["new_folder"] == \
        "Angie Sage/Septimus Heap/2013 - Flyte [Septimus Heap 3]"
    assert build_mod.probe_format_tags(
        str(tmp_path / "out" / row["new_folder"] / "Flyte.m4b")
    )["title"] == "[3] Flyte"
    assert build_mod.probe_format_tags(
        str(tmp_path / "out" / row["new_folder"] / "Flyte.m4b")
    )["sort_album"] == "Septimus Heap - 03"


def test_position_without_name_skips_folder_check(client, monkeypatch):
    # A series book whose name cannot be resolved must not be
    # moved out of its series folder on a guess.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / "Fyre" / \
        "Fyre.m4b"
    _make_m4b(book, "[7] Fyre", "Angie Sage", year="2013",
              album="[7] Fyre")
    data = _scan(c)
    assert data["applied"] == []
    assert data["problems"] == []
    assert data["already_fine"] == 1


def test_lookup_supplies_position_then_auto_applies(client, monkeypatch):
    c, tmp_path = client
    _lookup_series(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Flyte" / "Flyte.m4b"
    _make_m4b(book, "Flyte", "Angie Sage", year="2013",
              chapters=_chapters())
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["title", "album", "albumsort",
                                             "move"]
    assert data["applied"][0]["series_source"] == "lookup"
    dest = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte.m4b"
    assert dest.is_file()
    assert build_mod.probe_format_tags(str(dest))["title"] == "[2] Flyte"
    assert build_mod.probe_format_tags(str(dest))["sort_album"] == \
        "Septimus Heap - 02"
    assert len(build_mod.probe_chapters(str(dest))) == 2
    assert _scan(c)["applied"] == []


def test_mixed_library_separate_books_auto_apply(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    # A lone book with a small title fix (Fyre, not Flyte: the
    # Mixed folder's Flyte must not duplicate a book already
    # sitting in its destination folder).
    auto = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Fyre [Septimus Heap 7]" / "Fyre (2013) [Septimus Heap 7].m4b"
    _make_m4b(auto, "Fyre", "Angie Sage", year="2013")
    # Two clearly separate books sharing one folder (different
    # titles, different embedded positions) no longer need
    # approval — each auto-applies into its own series folder.
    mixed = out / "Angie Sage" / "Mixed"
    _make_m4b(mixed / "Flyte [Septimus Heap 2].m4b", "[2] Flyte",
              "Angie Sage", year="2013")
    _make_m4b(mixed / "Physik [Septimus Heap 3].m4b", "[3] Physik",
              "Angie Sage", year="2013")
    fine = out / "Ann Author" / "The Tagged Book" / "The Tagged Book.m4b"
    _make_m4b(fine, "The Tagged Book", "Ann Author", year="2020")
    data = _scan(c)
    assert data["scanned"] == 4
    assert len(data["applied"]) == 3
    assert data["already_fine"] == 1
    assert data["problems"] == []
    assert not (mixed / "Flyte [Septimus Heap 2].m4b").exists()
    assert not (mixed / "Physik [Septimus Heap 3].m4b").exists()
    assert (out / "Angie Sage" / "Septimus Heap" /
            "2013 - Flyte [Septimus Heap 2]" /
            "Flyte [Septimus Heap 2].m4b").is_file()
    assert (out / "Angie Sage" / "Septimus Heap" /
            "2013 - Physik [Septimus Heap 3]" /
            "Physik [Septimus Heap 3].m4b").is_file()


# --- Flagged problems: approval required ----------------------------------

def test_multi_file_folder_separate_books_auto_apply(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    second = mixed / "Physik [Septimus Heap 3].m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[3] Physik", "Angie Sage", year="2013")
    data = _scan(c)
    assert data["problems"] == []
    assert len(data["applied"]) == 2
    # Both moved into their own series folders by the scan.
    assert not first.is_file() and not second.is_file()
    dest_first = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte [Septimus Heap 2].m4b"
    dest_second = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Physik [Septimus Heap 3]" / "Physik [Septimus Heap 3].m4b"
    assert dest_first.is_file() and dest_second.is_file()
    assert build_mod.probe_format_tags(str(dest_first))["title"] == \
        "[2] Flyte"
    assert build_mod.probe_format_tags(str(dest_second))["title"] == \
        "[3] Physik"


def test_destination_exists_flagged_and_approve_overwrites(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Angie Sage" / "Flyte" / "Flyte [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013")
    dest = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte [Septimus Heap 2].m4b"
    _make_m4b(dest, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    # The already-placed book gets its missing ALBUMSORT (and its
    # bare album) as small fixes; the move itself still needs
    # approval.
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["album", "albumsort"]
    assert data["applied"][0]["new_album_sort"] == "Septimus Heap - 02"
    assert len(data["problems"]) == 1
    assert data["problems"][0]["reason"] == "Already in Plex"
    assert data["problems"][0]["can_approve"] is True
    assert book.is_file()  # the scan overwrote nothing
    done = _approve(c, data["problems"])
    assert len(done["applied"]) == 1
    assert done["applied"][0]["applied"] == ["album", "albumsort", "move"]
    assert not book.exists()
    assert dest.is_file()
    assert build_mod.probe_format_tags(str(dest))["title"] == "[2] Flyte"


def test_destination_folder_occupied_flagged(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Angie Sage" / "Flyte" / "Flyte [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013")
    # An untagged audiobook already sitting in the destination
    # folder: moving Flyte in would leave two books in one folder.
    # (Its "[9]" prefix keeps it out of this folder's "[2]" hint
    # — without one, the folder hint would retag it as book 2.)
    occupant = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Other.m4b"
    _make_m4b(occupant, "[9] Other", "", year="")
    data = _scan(c)
    # The occupant gets its missing ALBUMSORT (and its bare
    # album) as small fixes (its "[9]" prefix is the authority
    # for its position); the move itself still needs approval.
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["album", "albumsort"]
    assert data["applied"][0]["new_album_sort"] == "Septimus Heap - 09"
    assert len(data["problems"]) == 1
    assert "Destination folder already holds an audiobook" in \
        data["problems"][0]["reason"]
    assert book.is_file()
    done = _approve(c, data["problems"])
    assert len(done["applied"]) == 1
    assert not book.exists()
    assert occupant.is_file()


def test_unreadable_flagged_without_approve(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    good = out / "Ann Author" / "Good" / "Good.m4b"
    _make_m4b(good, "Good", "Ann Author", year="2020")
    bad = out / "Ann Author" / "Bad" / "Bad.m4b"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"this is not an m4b at all")
    (out / "Ann Author" / "Good" / "notes.txt").write_text("hi")
    # (A .mp3 in the folder would be scanned as an audiobook now
    # — see test_batch_multifile_groups — so no stray .mp3 here.)
    (out / "Ann Author" / "Good" / "._Good.m4b").write_bytes(b"x")
    data = _scan(c)
    assert data["scanned"] == 2
    assert data["applied"] == []
    assert data["already_fine"] == 1
    assert len(data["problems"]) == 1
    problem = data["problems"][0]
    assert problem["rel_path"] == "Ann Author/Bad/Bad.m4b"
    assert problem["reason"] == batch_mod._DAMAGED_PLAIN
    assert "Unreadable" in (problem.get("technical_detail") or "")
    assert problem["can_approve"] is False


def test_approve_revalidates_changed_file(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    # A second copy carrying the same title tag, no part numbers:
    # the folder cannot be told apart, so both books stay flagged
    # (the approval row these tests need) instead of auto-applying.
    second = mixed / "Flyte [Septimus Heap 2] (copy).m4b"
    _make_m4b(first, "Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    row = next(p for p in data["problems"]
               if p["filename"] == "Flyte [Septimus Heap 2].m4b")
    # Someone fixes the title by hand between scan and approve.
    staging = str(tmp_path / "data" / "temp" / "hand.m4b")
    build_mod.rewrite_title_tag(str(first), "[2] Flyte", staging,
                                str(tmp_path / "data" / "temp"))
    build_mod.move_file(staging, str(first))
    done = _approve(c, [row])
    assert done["applied"] == []
    assert len(done["skipped"]) == 1
    assert done["skipped"][0]["reason"] == "Changed since scan."
    # The hand fix stands; the stale row changed nothing.
    assert build_mod.probe_format_tags(str(first))["title"] == "[2] Flyte"
    assert first.is_file()


def test_approve_rejects_outside_output_dir(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    elsewhere = tmp_path / "elsewhere" / "Sneaky.m4b"
    _make_m4b(elsewhere, "Sneaky", "Ann Author", year="2020")
    row = {"path": str(elsewhere), "current_title": "Sneaky",
           "new_title": "[1] Sneaky", "current_folder": ".",
           "destination": None}
    done = _approve(c, [row])
    assert done["applied"] == []
    assert done["skipped"][0]["reason"] == "Outside Plex folder."
    assert elsewhere.is_file()
    assert build_mod.probe_format_tags(str(elsewhere))["title"] == "Sneaky"


def test_approve_empty_rows_is_400(client):
    c, tmp_path = client
    res = c.post("/api/batch-update/approve", json={"rows": []})
    assert res.status_code == 400
    assert res.get_json()["error"] == "No rows selected."


def test_scan_requires_output_dir(client, monkeypatch):
    c, tmp_path = client
    monkeypatch.setitem(app_mod.SETTINGS, "output_dir", "")
    res = c.post("/api/batch-update/scan")
    assert res.status_code == 400
    assert res.get_json()["error"] == "Plex folder not set."


def test_scan_is_post_only(client):
    c, tmp_path = client
    res = c.get("/api/batch-update/scan")
    assert res.status_code == 405


# --- Retag (stream copy) ---------------------------------------------------

def test_retitle_is_stream_copy_only(tmp_path):
    src = tmp_path / "book.m4b"
    _make_m4b(src, "Flyte", "Angie Sage", year="2013", chapters=_chapters())
    before = build_mod.probe(str(src))
    assert before["codec"] == "aac"
    assert len(build_mod.probe_chapters(str(src))) == 2
    staging = str(tmp_path / "retitled.m4b")
    result = build_mod.rewrite_title_tag(str(src), "[2] Flyte", staging,
                                         str(tmp_path))
    after = build_mod.probe(staging)
    assert abs(after["duration"] - before["duration"]) < 0.1
    assert after["codec"] == "aac"
    assert result["duration"] == pytest.approx(before["duration"], abs=0.1)
    tags = build_mod.probe_format_tags(staging)
    assert tags["title"] == "[2] Flyte"
    assert tags["album"] == "[2] Flyte"
    chapters = build_mod.probe_chapters(staging)
    assert [ch["title"] for ch in chapters] == ["Chapter 1", "Chapter 2"]
    # The source is untouched — the caller moves the staging file.
    assert build_mod.probe_format_tags(str(src))["title"] == "Flyte"


def test_retitle_preserves_existing_albumsort(tmp_path):
    # A retag must not wipe an ALBUMSORT the file already has:
    # ffmpeg's stream copy drops the soal atom, so the retag
    # carries it over. (Writing a NEW albumsort from series info
    # is a later build — this one only preserves.)
    from mutagen.mp4 import MP4
    src = tmp_path / "book.m4b"
    _make_m4b(src, "Flyte", "Angie Sage", year="2013")
    audio = MP4(str(src))
    audio["soal"] = ["Septimus Heap - 02"]
    audio.save()
    staging = str(tmp_path / "retitled.m4b")
    build_mod.rewrite_title_tag(str(src), "[2] Flyte", staging,
                                str(tmp_path))
    tags = build_mod.probe_format_tags(staging)
    assert tags["title"] == "[2] Flyte"
    assert tags["sort_album"] == "Septimus Heap - 02"


def test_retitle_rejects_empty_title(tmp_path):
    src = tmp_path / "book.m4b"
    _make_m4b(src, "Flyte", "Angie Sage")
    with pytest.raises(build_mod.BuildError):
        build_mod.rewrite_title_tag(str(src), "   ",
                                    str(tmp_path / "out.m4b"),
                                    str(tmp_path))


# --- Author canonicalisation ----------------------------------------------

def test_author_last_first_flipped_auto_applies(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Flyte" / "Flyte.m4b"
    _make_m4b(book, "Flyte", "Sage, Angie", year="2013")
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["author"]
    assert data["applied"][0]["new_artist"] == "Angie Sage"
    tags = build_mod.probe_format_tags(str(book))
    assert tags["album_artist"] == "Angie Sage"
    assert tags["sort_album_artist"] == "Sage, Angie"
    # The folder check used the canonical author too — the book
    # stayed in the "Angie Sage" folder, not a "Sage, Angie" one.
    assert not (tmp_path / "out" / "Sage, Angie").exists()
    assert _scan(c)["applied"] == []


def test_author_first_last_gets_sort_tag(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Flyte" / "Flyte.m4b"
    _make_m4b(book, "Flyte", "Angie Sage", year="2013", artist_sort=None)
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["author"]
    assert data["applied"][0]["new_artist"] is None
    assert data["applied"][0]["new_artist_sort"] == "Sage, Angie"
    tags = build_mod.probe_format_tags(str(book))
    assert tags["album_artist"] == "Angie Sage"
    assert tags["sort_album_artist"] == "Sage, Angie"


def test_author_single_word_sort_is_itself(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Madonna" / "Book" / "Book.m4b"
    _make_m4b(book, "Book", "Madonna", year="2020", artist_sort=None)
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["new_artist_sort"] == "Madonna"
    assert build_mod.probe_format_tags(
        str(book))["sort_album_artist"] == "Madonna"


def test_author_multi_comma_left_alone(client, monkeypatch):
    # Two or more commas cannot be flipped safely — the tag is
    # left exactly as it is, with no author fix proposed. (The
    # book sits in the folder plex_output would build for that
    # author — trailing dot dropped — so no folder fix either.)
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Sage, Angie, Jr" / "Book" / "Book.m4b"
    _make_m4b(book, "Book", "Sage, Angie, Jr.", year="2020",
              artist_sort=None)
    data = _scan(c)
    assert data["applied"] == []
    assert data["problems"] == []
    assert data["already_fine"] == 1
    assert build_mod.probe_format_tags(
        str(book))["album_artist"] == "Sage, Angie, Jr."


def test_author_two_forms_flagged(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    first = out / "Angie Sage" / "Flyte" / "Flyte.m4b"
    _make_m4b(first, "Flyte", "Angie Sage", year="2013")
    second = out / "Angie Sage" / "Physik" / "Physik.m4b"
    _make_m4b(second, "Physik", "Sage, Angie", year="2013")
    data = _scan(c)
    # The flipped file was fixed automatically…
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["author"]
    assert build_mod.probe_format_tags(
        str(second))["album_artist"] == "Angie Sage"
    # …and the split is flagged in the results, with the Plex
    # caveat: fixing the files alone does not merge the entries
    # already split in Plex.
    assert len(data["author_splits"]) == 1
    split = data["author_splits"][0]
    assert sorted(split["forms"]) == ["Angie Sage", "Sage, Angie"]
    assert split["canonical"] == "Angie Sage"
    assert "will not merge" in data["author_split_note"]
    assert "merge them once in Plex Web" in data["author_split_note"]


def test_author_split_note_absent_when_no_split(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Flyte" / "Flyte.m4b"
    _make_m4b(book, "Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert data["author_splits"] == []
    assert data["author_split_note"] == ""


def test_retitle_writes_artist_sort_and_genre(tmp_path):
    src = tmp_path / "book.m4b"
    _make_m4b(src, "Flyte", "Angie Sage", year="2013",
              chapters=_chapters(), artist_sort="Wrong, Sort",
              genre="Cozy")
    before = build_mod.probe(str(src))
    staging = str(tmp_path / "retitled.m4b")
    build_mod.rewrite_title_tag(str(src), "[2] Flyte", staging,
                                str(tmp_path), artist="Angie Sage",
                                artist_sort="Sage, Angie",
                                genre="Fantasy; LitRPG")
    after = build_mod.probe(staging)
    assert abs(after["duration"] - before["duration"]) < 0.1
    assert after["codec"] == "aac"
    tags = build_mod.probe_format_tags(staging)
    assert tags["title"] == "[2] Flyte"
    assert tags["album_artist"] == "Angie Sage"
    assert tags["sort_album_artist"] == "Sage, Angie"
    assert tags["genre"] == "Fantasy; LitRPG"
    assert [c["title"] for c in
            build_mod.probe_chapters(staging)] == ["Chapter 1",
                                                   "Chapter 2"]


def test_retitle_preserves_existing_artist_sort(tmp_path):
    # A retag with no artist override must not wipe the soaa
    # atom the file already has (ffmpeg's stream copy drops it).
    from mutagen.mp4 import MP4
    src = tmp_path / "book.m4b"
    _make_m4b(src, "Flyte", "Angie Sage", year="2013")
    audio = MP4(str(src))
    audio["soal"] = ["Septimus Heap - 02"]
    audio.save()
    staging = str(tmp_path / "retitled.m4b")
    build_mod.rewrite_title_tag(str(src), "[2] Flyte", staging,
                                str(tmp_path))
    tags = build_mod.probe_format_tags(staging)
    assert tags["sort_album"] == "Septimus Heap - 02"
    assert tags["sort_album_artist"] == "Sage, Angie"


# --- Genre categories -------------------------------------------------------

def test_genre_categories_written(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020")
    data = _scan_json(c, {"categories": "Fantasy; LitRPG"})
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["genre"]
    assert data["applied"][0]["new_genre"] == "Fantasy; LitRPG"
    assert build_mod.probe_format_tags(str(book))["genre"] == \
        "Fantasy; LitRPG"
    assert _scan_json(c, {"categories": "Fantasy; LitRPG"})["applied"] == []


def test_genre_merges_existing(client, monkeypatch):
    # Existing genres are kept (union, deduped) — never wiped.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020",
              genre="Cozy")
    data = _scan_json(c, {"categories": "Fantasy"})
    assert data["applied"][0]["new_genre"] == "Fantasy; Cozy"
    assert build_mod.probe_format_tags(str(book))["genre"] == \
        "Fantasy; Cozy"


def test_genre_categories_only_no_series_name(client, monkeypatch):
    # FINAL rule: Genre is categories ONLY — a series name never
    # goes in Genre, even for a series book. Series live in Plex
    # collections instead.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "Flyte", "Angie Sage", year="2013")
    data = _scan_json(c, {"categories": "Fantasy; LitRPG"})
    row = data["applied"][0]
    assert "genre" in row["applied"]
    assert row["new_genre"] == "Fantasy; LitRPG"
    assert "Septimus Heap" not in row["new_genre"]
    assert build_mod.probe_format_tags(str(book))["genre"] == \
        "Fantasy; LitRPG"


def test_genre_no_categories_no_change(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["title", "album", "albumsort"]
    assert data["applied"][0]["new_genre"] is None


def test_genre_dedup_case_insensitive(client, monkeypatch):
    # "fantasy" on the file and "Fantasy" in the categories are
    # the same genre — no rewrite, no churn.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020",
              genre="fantasy")
    data = _scan_json(c, {"categories": "Fantasy"})
    assert data["applied"] == []
    assert data["already_fine"] == 1
    assert build_mod.probe_format_tags(str(book))["genre"] == "fantasy"


def test_genre_no_collection_or_mood_tags(client, monkeypatch):
    # Collections and moods are NOT handled by the tab: Plex
    # reads no tag for collections (manual in Plex only) and
    # ignores Mood tags — so the retag writes neither.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020")
    _scan_json(c, {"categories": "Fantasy"})
    tags = build_mod.probe_format_tags(str(book))
    assert "collection" not in tags
    assert "mood" not in tags
    assert tags["genre"] == "Fantasy"


def test_categories_persisted_in_settings(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    res = c.post("/api/settings", json={"categories": "Fantasy; LitRPG"})
    assert res.status_code == 200
    assert res.get_json()["ok"] is True
    assert res.get_json()["settings"]["categories"] == "Fantasy; LitRPG"
    res = c.get("/api/settings")
    assert res.get_json()["categories"] == "Fantasy; LitRPG"
    # A scan with no categories in the body uses the saved ones.
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020")
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["new_genre"] == "Fantasy; LitRPG"


# --- Per-series list ---------------------------------------------------------

def test_series_list_groups_multi_author_series(client, monkeypatch):
    # The Horus Heresy pain case: books by different authors in
    # one series appear under that series, in reading order.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    _make_m4b(out / "Dan Abnett" / "Horus Heresy" /
              "2013 - Horus Rising [Horus Heresy 1]" /
              "Horus Rising.m4b", "[1] Horus Rising", "Dan Abnett",
              year="2013", album_sort="Horus Heresy - 01",
              album="[1] Horus Rising")
    _make_m4b(out / "Dan Abnett" / "Horus Heresy" /
              "2013 - False Gods [Horus Heresy 2]" /
              "False Gods.m4b", "[2] False Gods", "Dan Abnett",
              year="2013", album_sort="Horus Heresy - 02",
              album="[2] False Gods")
    _make_m4b(out / "Graham McNeill" / "Horus Heresy" /
              "2013 - Galaxy in Flames [Horus Heresy 3]" /
              "Galaxy in Flames.m4b", "[3] Galaxy in Flames",
              "Graham McNeill", year="2013",
              album_sort="Horus Heresy - 03",
              album="[3] Galaxy in Flames")
    data = _scan(c)
    assert data["applied"] == []  # already correct — list is the point
    assert len(data["series_list"]) == 1
    series = data["series_list"][0]
    assert series["series"] == "Horus Heresy"
    assert [(b["position"], b["title"], b["author"])
            for b in series["books"]] == [
        ("1", "Horus Rising", "Dan Abnett"),
        ("2", "False Gods", "Dan Abnett"),
        ("3", "Galaxy in Flames", "Graham McNeill"),
    ]


def test_series_list_skips_standalone_books(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020")
    data = _scan(c)
    assert data["series_list"] == []


# --- ALBUMSORT + companion series atoms -------------------------------

def test_albumsort_auto_applies_for_series_book(client, monkeypatch):
    # Title and folder already right, ALBUMSORT missing: the scan
    # writes it (padded) plus the companion atoms, and a second
    # scan finds nothing left to do.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert len(data["applied"]) == 1
    row = data["applied"][0]
    assert row["applied"] == ["album", "albumsort"]
    assert row["current_album_sort"] == ""
    assert row["new_album_sort"] == "Septimus Heap - 02"
    tags = build_mod.probe_format_tags(str(book))
    assert tags["sort_album"] == "Septimus Heap - 02"
    assert tags["album"] == "[2] Flyte"
    assert tags["grouping"] == "Septimus Heap, Book 2"
    assert tags["SERIES"] == "Septimus Heap"
    assert tags["SERIES-PART"] == "2"
    assert _scan(c)["applied"] == []


def test_albumsort_already_correct_stays_fine(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013",
              album_sort="Septimus Heap - 02", album="[2] Flyte")
    data = _scan(c)
    assert data["applied"] == []
    assert data["problems"] == []
    assert data["already_fine"] == 1


def test_albumsort_stale_unpadded_value_corrected(client, monkeypatch):
    # An unpadded "Septimus Heap - 2" sorts after book 10 — the
    # scan corrects it to the padded form.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013",
              album_sort="Septimus Heap - 2")
    data = _scan(c)
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["album", "albumsort"]
    assert data["applied"][0]["current_album_sort"] == "Septimus Heap - 2"
    assert data["applied"][0]["new_album_sort"] == "Septimus Heap - 02"
    assert build_mod.probe_format_tags(str(book))["sort_album"] == \
        "Septimus Heap - 02"


def test_albumsort_decimal_position_not_padded(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Novella [Septimus Heap 1.5]" / \
        "Novella (2013) [Septimus Heap 1.5].m4b"
    _make_m4b(book, "Novella", "Angie Sage", year="2013")
    data = _scan(c)
    assert len(data["applied"]) == 1
    row = data["applied"][0]
    assert row["new_title"] == "[1.5] Novella"
    assert row["new_album_sort"] == "Septimus Heap - 1.5"
    assert build_mod.probe_format_tags(str(book))["sort_album"] == \
        "Septimus Heap - 1.5"
    assert build_mod.probe_format_tags(str(book))["SERIES-PART"] == "1.5"


def test_albumsort_no_series_no_change(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020")
    data = _scan(c)
    assert data["applied"] == []
    assert data["already_fine"] == 1
    assert build_mod.probe_format_tags(str(book)).get("sort_album") \
        is None


def test_albumsort_preview_row_shows_padded_form(client, monkeypatch):
    # The preview / findings views render the row's fields, so
    # the padded sort form must be in the row itself: current
    # value (or none) and the new padded value.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    # A second copy carrying the same title tag, no part numbers:
    # the folder cannot be told apart, so both books stay flagged
    # (the approval row these tests need) instead of auto-applying.
    second = mixed / "Flyte [Septimus Heap 2] (copy).m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert len(data["problems"]) == 2
    row = next(p for p in data["problems"]
               if p["filename"] == "Flyte [Septimus Heap 2].m4b")
    assert row["current_album_sort"] == ""
    assert row["new_album_sort"] == "Septimus Heap - 02"
    assert "albumsort" in row["changes"]
    assert row["current_album"] == ""
    assert row["new_album"] == "[2] Flyte"
    assert "album" in row["changes"]


def test_approve_revalidates_changed_albumsort(client, monkeypatch):
    from mutagen.mp4 import MP4
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    # A second copy carrying the same title tag, no part numbers:
    # the folder cannot be told apart, so both books stay flagged
    # (the approval row these tests need) instead of auto-applying.
    second = mixed / "Flyte [Septimus Heap 2] (copy).m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    row = next(p for p in data["problems"]
               if p["filename"] == "Flyte [Septimus Heap 2].m4b")
    # Someone fixes the ALBUMSORT by hand between scan and approve.
    audio = MP4(str(first))
    audio["soal"] = ["Septimus Heap - 02"]
    audio.save()
    done = _approve(c, [row])
    assert done["applied"] == []
    assert len(done["skipped"]) == 1
    assert done["skipped"][0]["reason"] == "Changed since scan."
    assert build_mod.probe_format_tags(str(first))["sort_album"] == \
        "Septimus Heap - 02"


# --- Album mirror ----------------------------------------------------------

def test_album_fix_proposed_when_title_prefixed_but_album_bare(
        client, monkeypatch):
    # The Flashback case: the track title already carries "[2]"
    # but the album tag is bare, so Plex lists the book bare.
    # The scan fixes just the album (title untouched) and a
    # second scan finds nothing left to do.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013",
              album_sort="Septimus Heap - 02", album="Flyte")
    data = _scan(c)
    assert len(data["applied"]) == 1
    row = data["applied"][0]
    assert row["applied"] == ["album"]
    assert row["current_album"] == "Flyte"
    assert row["new_album"] == "[2] Flyte"
    assert row["new_title"] is None
    tags = build_mod.probe_format_tags(str(book))
    assert tags["title"] == "[2] Flyte"
    assert tags["album"] == "[2] Flyte"
    assert _scan(c)["applied"] == []


def test_album_fix_applies_through_approve_when_flagged(
        client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    # A second copy carrying the same title tag, no part numbers:
    # the folder cannot be told apart, so both books stay flagged
    # (the approval row these tests need) instead of auto-applying.
    second = mixed / "Flyte [Septimus Heap 2] (copy).m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    row = next(p for p in data["problems"]
               if p["filename"] == "Flyte [Septimus Heap 2].m4b")
    assert row["new_album"] == "[2] Flyte"
    assert row["new_title"] is None
    done = _approve(c, [row])
    assert len(done["applied"]) == 1
    assert done["applied"][0]["applied"] == ["album", "albumsort", "move"]
    dest = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte [Septimus Heap 2].m4b"
    assert dest.is_file()
    tags = build_mod.probe_format_tags(str(dest))
    assert tags["title"] == "[2] Flyte"
    assert tags["album"] == "[2] Flyte"
    assert second.is_file()  # the other book is untouched


def test_album_already_matching_stays_fine(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte (2013) [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013",
              album_sort="Septimus Heap - 02", album="[2] Flyte")
    data = _scan(c)
    assert data["applied"] == []
    assert data["problems"] == []
    assert data["already_fine"] == 1


def test_album_no_fix_without_series_position(client, monkeypatch):
    # No series position, no album fix — a standalone book's
    # album is left exactly as it is.
    c, tmp_path = client
    _lookup_none(monkeypatch)
    book = tmp_path / "out" / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    _make_m4b(book, "The Tagged Book", "Ann Author", year="2020",
              album="The Tagged Book")
    data = _scan(c)
    assert data["applied"] == []
    assert data["already_fine"] == 1
    assert build_mod.probe_format_tags(str(book))["album"] == \
        "The Tagged Book"


def test_approve_revalidates_changed_album(client, monkeypatch):
    from mutagen.mp4 import MP4
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    # A second copy carrying the same title tag, no part numbers:
    # the folder cannot be told apart, so both books stay flagged
    # (the approval row these tests need) instead of auto-applying.
    second = mixed / "Flyte [Septimus Heap 2] (copy).m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    row = next(p for p in data["problems"]
               if p["filename"] == "Flyte [Septimus Heap 2].m4b")
    # Someone fixes the album by hand between scan and approve.
    audio = MP4(str(first))
    audio["©alb"] = ["[2] Flyte"]
    audio.save()
    done = _approve(c, [row])
    assert done["applied"] == []
    assert len(done["skipped"]) == 1
    assert done["skipped"][0]["reason"] == "Changed since scan."
    assert build_mod.probe_format_tags(str(first))["album"] == \
        "[2] Flyte"


# --- Tab wiring ------------------------------------------------------------

def test_batch_tab_markup_exists():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    html = open(os.path.join(root, "templates", "index.html")).read()
    assert 'data-tab="batch"' in html
    assert 'id="tab-batch"' in html
    assert 'id="batch-scan"' in html
    assert 'id="batch-applied-list"' in html
    assert 'id="batch-problems-list"' in html
    assert 'id="batch-categories"' in html
    assert 'id="batch-save-categories"' in html
    assert 'id="batch-splits-list"' in html
    assert 'id="batch-series-list"' in html
    assert 'id="batch-build-collections"' in html
    assert 'id="batch-collections-list"' in html
    assert 'id="batch-collections-msg"' in html
    # The Genre-source note lives on the tab: the library's Genre
    # source must be "Embedded tags" (a Plex-side setting).
    assert "Embedded tags" in html
    # The old model is gone: no checkboxes, no Apply-all button.
    assert 'id="batch-apply"' not in html
    assert 'id="batch-list"' not in html
    assert "data-batch-idx" not in html
    js = open(os.path.join(root, "static", "app.js")).read()
    assert "scanBatch" in js
    assert "buildCollections" in js
    assert "/api/batch-update/scan" in js
    assert "/api/batch-update/approve" in js
    assert "/api/batch-update/collections" in js
    assert "/api/batch-update/apply" not in js
    assert "batch-apply" not in js
    # The preview / findings views show the ALBUMSORT change in
    # its padded form.
    assert "new_album_sort" in js
    assert "Album sort" in js
