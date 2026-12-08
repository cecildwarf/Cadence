"""Batch update: multi-file folder groups (.m4b + .mp3).

A folder holding several audiobooks is classified before any
fix runs (see batch_update.classify_folder_group):

- clearly separate books (different titles/positions) auto-apply
  one by one — no approval;
- parts of one book (one identity, distinct part numbers) auto-
  combine into a single .m4b, and the parts move to Processed
  (never deleted);
- anything unclear (same title with no part numbers, no title
  tags, duplicate part numbers, ...) stays flagged for approval
  with the reason saying WHY it cannot be decided.

.mp3 files are audiobooks too: they are scanned, counted in
folder counts, and a fixed .mp3 lands as .m4b.
"""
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

    title None writes no title tag at all (for the no-title-tag
    case). artist_sort "auto" writes the correct Album Artist
    Sort for the author; an explicit string writes that; None
    writes no sort tag.
    """
    from mutagen.mp4 import MP4
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta_path = path + ".ffmeta"
    metadata = {"artist": author, "album_artist": author,
                "date": year, "album": album}
    if title is not None:
        metadata["title"] = title
    build_mod.write_ffmetadata(chapters or [], meta_path,
                               metadata=metadata)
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


def _make_mp3(path, title, author, year="", seconds=4, genre=""):
    """Tone .mp3 with real ID3 tags."""
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    args = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency=440:duration={seconds}",
            "-c:a", "libmp3lame", "-b:a", "128k",
            "-metadata", f"title={title}",
            "-metadata", f"artist={author}",
            "-metadata", f"album_artist={author}",
            "-metadata", f"date={year}"]
    if genre:
        args += ["-metadata", f"genre={genre}"]
    args.append(path)
    subprocess.run(args, check=True, timeout=120)


def _chapters():
    return [{"title": "Chapter 1", "duration": 2},
            {"title": "Chapter 2", "duration": 2}]


def _lookup_none(monkeypatch):
    monkeypatch.setattr(app_mod, "_batch_lookup",
                        lambda title, author, duration: None)


def _lookup_grimm(monkeypatch):
    def fake(title, author, duration):
        return {"series": "The Sisters Grimm",
                "series_position": "3", "year": "2007",
                "author": "Michael Buckley"}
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


def _result(path, filename, current_title, title, author,
           series="", position="", source="none", has_title=True):
    """A scan_book-shaped result for classify_folder_group."""
    return {"path": path, "filename": filename,
            "current_title": current_title, "title": title,
            "author": author, "raw_author": author,
            "series": series, "series_position": position,
            "series_source": source, "has_title_tag": has_title}


# --- Separate books: no approval ------------------------------------------

def test_separate_books_auto_process(client, monkeypatch):
    """The Sisters Grimm case: two books sharing one folder,
    distinct titles and embedded positions, auto-apply into
    their own series folders with no approval."""
    c, tmp_path = client
    _lookup_grimm(monkeypatch)
    out = tmp_path / "out"
    folder = out / "Michael Buckley" / "The Sisters Grimm"
    first = folder / "The Unusual Suspects.m4b"
    second = folder / "Magic and Other Misdemeanors.m4b"
    _make_m4b(first, "[3] The Unusual Suspects", "Michael Buckley",
              year="2007")
    _make_m4b(second, "[5] Magic and Other Misdemeanors",
              "Michael Buckley", year="2007")
    data = _scan(c)
    assert data["problems"] == []
    assert len(data["applied"]) == 2
    assert not first.exists() and not second.exists()
    dest_first = out / "Michael Buckley" / "The Sisters Grimm" / \
        "2007 - The Unusual Suspects [The Sisters Grimm 3]" / \
        "The Unusual Suspects.m4b"
    dest_second = out / "Michael Buckley" / "The Sisters Grimm" / \
        "2007 - Magic and Other Misdemeanors [The Sisters Grimm 5]" / \
        "Magic and Other Misdemeanors.m4b"
    assert dest_first.is_file() and dest_second.is_file()
    tags = build_mod.probe_format_tags(str(dest_first))
    assert tags["title"] == "[3] The Unusual Suspects"
    assert tags["album"] == "[3] The Unusual Suspects"
    assert tags["sort_album"] == "The Sisters Grimm - 03"
    assert build_mod.probe_format_tags(str(dest_second))["title"] == \
        "[5] Magic and Other Misdemeanors"


def test_mixed_mp3_m4b_separate_books_auto_process(client, monkeypatch):
    """One .m4b + one .mp3 in a folder is a 2-book folder, and
    distinct titles mean separate books: both auto-process, and
    the fixed .mp3 lands as .m4b."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Author Y" / "Mixed"
    mp3 = mixed / "Book One.mp3"
    m4b = mixed / "Book Two.m4b"
    _make_mp3(mp3, "Book One", "Author Y", year="2021")
    _make_m4b(m4b, "Book Two", "Author Y", year="2021")
    assert batch_mod._count_audiobooks(str(mixed)) == 2
    data = _scan(c)
    assert data["scanned"] == 2
    assert data["problems"] == []
    assert len(data["applied"]) == 2
    assert not mp3.exists() and not m4b.exists()
    dest_mp3 = out / "Author Y" / "Book One" / "Book One.m4b"
    dest_m4b = out / "Author Y" / "Book Two" / "Book Two.m4b"
    assert dest_mp3.is_file() and dest_m4b.is_file()
    assert build_mod.probe_format_tags(str(dest_mp3))["title"] == \
        "Book One"


def test_mp3_book_scanned_and_fixed_as_m4b(client, monkeypatch):
    """A lone .mp3 book is scanned and fixed exactly like an
    .m4b — the fixed file lands as .m4b."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Author Z" / "Wrong Folder" / "Book One.mp3"
    _make_mp3(book, "Book One", "Author Z", year="2021")
    data = _scan(c)
    assert data["scanned"] == 1
    assert len(data["applied"]) == 1
    assert "move" in data["applied"][0]["applied"]
    assert data["applied"][0]["destination"].endswith(".m4b")
    assert not book.exists()
    dest = out / "Author Z" / "Book One" / "Book One.m4b"
    assert dest.is_file()
    assert build_mod.probe_format_tags(str(dest))["title"] == "Book One"


def test_retag_only_mp3_converts_in_place(client, monkeypatch):
    """An .mp3 in the right folder with only a tag fix converts
    to .m4b in place, with the corrected tags."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.mp3"
    _make_mp3(book, "The Tagged Book", "Ann Author", year="2020")
    data = _scan_json(c, {"categories": "Fantasy; LitRPG"})
    assert len(data["applied"]) == 1
    # The .mp3 -> .m4b conversion is itself a move (the file
    # changes name), alongside the tag fixes.
    assert data["applied"][0]["applied"] == ["author", "genre", "move"]
    assert not book.exists()
    dest = out / "Ann Author" / "The Tagged Book" / \
        "The Tagged Book.m4b"
    assert dest.is_file()
    tags = build_mod.probe_format_tags(str(dest))
    assert tags["genre"] == "Fantasy; LitRPG"
    assert tags["title"] == "The Tagged Book"


# --- Parts: auto-combine ---------------------------------------------------

def _dune_parts(tmp_path):
    out = tmp_path / "out"
    folder = out / "Frank Herbert" / "Dune"
    first = folder / "Dune Part 1.m4b"
    second = folder / "Dune Part 2.m4b"
    _make_m4b(first, "Dune Part 1", "Frank Herbert", year="1965",
              chapters=_chapters())
    _make_m4b(second, "Dune Part 2", "Frank Herbert", year="1965",
              chapters=_chapters())
    return first, second


def test_parts_auto_combine(client, monkeypatch):
    """Two part files combine into one .m4b with merged chapters;
    the parts move to Processed, never deleted."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    first, second = _dune_parts(tmp_path)
    data = _scan(c)
    assert data["scanned"] == 2
    assert data["problems"] == []
    assert len(data["applied"]) == 1
    assert data["applied"][0]["applied"] == ["title"]
    merged = tmp_path / "out" / "Frank Herbert" / "Dune" / "Dune.m4b"
    assert data["applied"][0]["destination"] == str(merged)
    assert merged.is_file()
    assert not first.exists() and not second.exists()
    info = build_mod.probe(str(merged))
    assert abs(info["duration"] - 8.0) < 0.5
    chapters = build_mod.probe_chapters(str(merged))
    assert [ch["title"] for ch in chapters] == \
        ["Chapter 1", "Chapter 2", "Chapter 1", "Chapter 2"]
    assert [round(ch["start_sec"], 1) for ch in chapters] == \
        [0.0, 2.0, 4.0, 6.0]
    tags = build_mod.probe_format_tags(str(merged))
    assert tags["title"] == "Dune"
    assert tags["album"] == "Dune"
    # Parts are in Processed (the inbox fallback), not deleted.
    processed = tmp_path / "inbox" / "Processed" / "Frank Herbert" / \
        "Dune"
    assert (processed / "Dune Part 1.m4b").is_file()
    assert (processed / "Dune Part 2.m4b").is_file()
    assert data["already_fine"] == 0


def test_parts_sequence_gap_still_combines(client, monkeypatch):
    """Distinct part numbers with a gap (1 and 3) still combine
    — the gap is logged, not a reason to ask."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    folder = out / "Frank Herbert" / "Dune"
    first = folder / "Dune Part 1.m4b"
    third = folder / "Dune Part 3.m4b"
    _make_m4b(first, "Dune Part 1", "Frank Herbert", year="1965")
    _make_m4b(third, "Dune Part 3", "Frank Herbert", year="1965")
    data = _scan(c)
    assert data["problems"] == []
    assert len(data["applied"]) == 1
    merged = out / "Frank Herbert" / "Dune" / "Dune.m4b"
    assert merged.is_file()
    assert abs(build_mod.probe(str(merged))["duration"] - 8.0) < 0.5


def test_combine_processed_unset_flagged(tmp_path):
    """With no Processed folder set there is nowhere safe for
    the parts to go, so the combine becomes an actionable
    problem instead of running."""
    out = tmp_path / "out"
    temp = tmp_path / "temp"
    out.mkdir(parents=True)
    temp.mkdir(parents=True)
    folder = out / "Frank Herbert" / "Dune"
    first = folder / "Dune Part 1.m4b"
    second = folder / "Dune Part 2.m4b"
    _make_m4b(first, "Dune Part 1", "Frank Herbert", year="1965")
    _make_m4b(second, "Dune Part 2", "Frank Herbert", year="1965")
    result = batch_mod.run_scan(str(out), str(temp),
                                lookup_fn=lambda *a: None,
                                categories=[], processed_dir="")
    assert result["applied"] == []
    assert len(result["problems"]) == 1
    problem = result["problems"][0]
    assert problem["can_approve"] is True
    assert "Processed folder not set" in problem["reason"]
    assert problem["combine_paths"] == [str(first), str(second)]
    assert problem["combine_part_numbers"] == [1, 2]
    # Nothing touched: both parts still where they were.
    assert first.is_file() and second.is_file()
    assert not problem["destination"] or \
        not os.path.exists(problem["destination"])


def test_approve_retries_combine_after_processed_set(client, monkeypatch):
    """A combine flagged because Processed was unset retries
    cleanly from an Approve tap once Processed is set."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    # No inbox and no configured Processed: _processed_dir() is "".
    app_mod.SETTINGS.update({"inbox_dir": "", "processed_dir": ""})
    first, second = _dune_parts(tmp_path)
    data = _scan(c)
    assert len(data["problems"]) == 1
    assert "Processed folder not set" in data["problems"][0]["reason"]
    assert first.is_file() and second.is_file()
    processed = tmp_path / "processed"
    app_mod.SETTINGS.update({"processed_dir": str(processed)})
    done = _approve(c, data["problems"])
    assert done["skipped"] == []
    assert len(done["applied"]) == 1
    merged = tmp_path / "out" / "Frank Herbert" / "Dune" / "Dune.m4b"
    assert merged.is_file()
    assert not first.exists() and not second.exists()
    assert (processed / "Frank Herbert" / "Dune" /
            "Dune Part 1.m4b").is_file()


# --- Ambiguous: approval, with a clear reason ------------------------------

def test_ambiguous_same_title_no_markers_flagged(client, monkeypatch):
    """Same title, no part numbers: could be duplicate copies or
    unlabeled parts — flagged, nothing moved."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    folder = out / "Author X" / "Mixed"
    first = folder / "Same Title A.m4b"
    second = folder / "Same Title B.m4b"
    _make_m4b(first, "Same Title", "Author X", year="2020")
    _make_m4b(second, "Same Title", "Author X", year="2020")
    before = (build_mod.probe_format_tags(str(first))["title"],
              build_mod.probe_format_tags(str(second))["title"])
    data = _scan(c)
    assert data["applied"] == []
    assert len(data["problems"]) == 2
    assert all(p["can_approve"] for p in data["problems"])
    assert all("Shares a folder with 1 other audiobook"
               in p["reason"] for p in data["problems"])
    assert all("Can't tell if these are separate books or parts "
               "of one book — same title, no part numbers"
               in p["reason"] for p in data["problems"])
    assert first.is_file() and second.is_file()
    assert (build_mod.probe_format_tags(str(first))["title"],
            build_mod.probe_format_tags(str(second))["title"]) == before


def test_no_title_tags_flagged(client, monkeypatch):
    """Files with no title tag at all cannot be classified —
    flagged, nothing moved."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    folder = out / "Author Y" / "Mixed"
    first = folder / "Book A.m4b"
    second = folder / "Book B.m4b"
    _make_m4b(first, None, "Author Y", year="2020")
    _make_m4b(second, None, "Author Y", year="2020")
    data = _scan(c)
    assert data["applied"] == []
    assert len(data["problems"]) == 2
    assert all("one or more files have no title tag"
               in p["reason"] for p in data["problems"])
    assert first.is_file() and second.is_file()


def test_mixed_codec_parts_flagged_nothing_touched(client, monkeypatch):
    """Parts with different audio codecs cannot be concatenated
    by stream-copy — flagged, nothing touched."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    folder = out / "Frank Herbert" / "Dune"
    first = folder / "Dune Part 1.m4b"
    second = folder / "Dune Part 2.mp3"
    _make_m4b(first, "Dune Part 1", "Frank Herbert", year="1965")
    _make_mp3(second, "Dune Part 2", "Frank Herbert", year="1965")
    data = _scan(c)
    assert data["applied"] == []
    assert len(data["problems"]) == 1
    problem = data["problems"][0]
    assert problem["can_approve"] is True
    assert "different audio formats" in problem["reason"]
    assert "can't combine" in problem["reason"]
    assert first.is_file() and second.is_file()
    assert not os.path.exists(problem["destination"])


# --- Gates still fire per book for separate books --------------------------

def test_separate_books_already_in_plex_gate_still_fires(client, monkeypatch):
    """Separate books auto-apply, but a book whose destination
    already exists still waits for approval — the other book
    still auto-applies."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    second = mixed / "Physik [Septimus Heap 3].m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[3] Physik", "Angie Sage", year="2013")
    dest = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte [Septimus Heap 2].m4b"
    _make_m4b(dest, "[2] Flyte", "Angie Sage", year="2013",
              album="[2] Flyte", album_sort="Septimus Heap - 02")
    data = _scan(c)
    assert data["scanned"] == 3
    assert len(data["applied"]) == 1
    assert data["already_fine"] == 1
    assert len(data["problems"]) == 1
    assert data["problems"][0]["reason"] == "Already in Plex"
    assert data["problems"][0]["path"] == str(first)
    assert first.is_file()
    assert not second.exists()
    assert (out / "Angie Sage" / "Septimus Heap" /
            "2013 - Physik [Septimus Heap 3]" /
            "Physik [Septimus Heap 3].m4b").is_file()


def test_separate_books_destination_occupied_gate_still_fires(
        client, monkeypatch):
    """Separate books auto-apply, but a book whose destination
    folder already holds another audiobook still waits."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    second = mixed / "Physik [Septimus Heap 3].m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[3] Physik", "Angie Sage", year="2013")
    occupant = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Physik [Septimus Heap 3]" / "Other.m4b"
    _make_m4b(occupant, "[9] Other", "", year="")
    data = _scan(c)
    assert data["scanned"] == 3
    assert len(data["problems"]) == 1
    assert "Destination folder already holds an audiobook" in \
        data["problems"][0]["reason"]
    assert data["problems"][0]["path"] == str(second)
    assert second.is_file()
    assert not first.exists()
    assert occupant.is_file()


# --- Classification, unit level --------------------------------------------

def test_classify_duplicate_part_numbers_ambiguous():
    a = _result("/x/Dune Part 2a.m4b", "Dune Part 2a.m4b",
                "Dune Part 2", "Dune Part 2", "Frank Herbert")
    b = _result("/x/Dune Part 2b.m4b", "Dune Part 2b.m4b",
                "Dune Part 2", "Dune Part 2", "Frank Herbert")
    verdict = batch_mod.classify_folder_group([a, b], [])
    assert verdict["verdict"] == "ambiguous"
    assert "two files both say Part 2" in verdict["ambiguity"]


def test_classify_title_filename_part_conflict_ambiguous():
    a = _result("/x/Dune Part 2.m4b", "Dune Part 2.m4b",
                "Dune Part 1", "Dune Part 1", "Frank Herbert")
    b = _result("/x/Dune Part 2b.m4b", "Dune Part 2b.m4b",
                "Dune Part 2", "Dune Part 2", "Frank Herbert")
    verdict = batch_mod.classify_folder_group([a, b], [])
    assert verdict["verdict"] == "ambiguous"
    assert "disagree on its part number" in verdict["ambiguity"]


def test_classify_parts_subgroup_mixed_with_another_book_ambiguous():
    a = _result("/x/Dune Part 1.m4b", "Dune Part 1.m4b",
                "Dune Part 1", "Dune Part 1", "Frank Herbert")
    b = _result("/x/Dune Part 2.m4b", "Dune Part 2.m4b",
                "Dune Part 2", "Dune Part 2", "Frank Herbert")
    c = _result("/x/Other.m4b", "Other.m4b",
                "Other", "Other", "Frank Herbert")
    verdict = batch_mod.classify_folder_group([a, b, c], [])
    assert verdict["verdict"] == "ambiguous"
    assert "mixes parts of one book with another book" in \
        verdict["ambiguity"]


def test_classify_word_part_numbers_are_parts():
    a = _result("/x/Dune Part One.m4b", "Dune Part One.m4b",
                "Dune Part One", "Dune Part One", "Frank Herbert")
    b = _result("/x/Dune Part Two.m4b", "Dune Part Two.m4b",
                "Dune Part Two", "Dune Part Two", "Frank Herbert")
    verdict = batch_mod.classify_folder_group([a, b], [])
    assert verdict["verdict"] == "parts"
    assert [n for _r, n in verdict["parts"]] == [1, 2]


def test_classify_book_n_is_not_a_part_number():
    a = _result("/x/Flyte.m4b", "Flyte.m4b",
                "[2] Flyte", "Flyte", "Angie Sage",
                series="Septimus Heap", position="2",
                source="embedded")
    b = _result("/x/Physik.m4b", "Physik.m4b",
                "[3] Physik", "Physik", "Angie Sage",
                series="Septimus Heap", position="3",
                source="embedded")
    verdict = batch_mod.classify_folder_group([a, b], [])
    assert verdict["verdict"] == "separate"


def test_classify_unreadable_file_is_ambiguous():
    a = _result("/x/Dune Part 1.m4b", "Dune Part 1.m4b",
                "Dune Part 1", "Dune Part 1", "Frank Herbert")
    verdict = batch_mod.classify_folder_group(
        [a], [{"path": "/x/Dune Part 2.m4b", "reason": "Unreadable"}])
    assert verdict["verdict"] == "ambiguous"
    assert "couldn't be read" in verdict["ambiguity"]
