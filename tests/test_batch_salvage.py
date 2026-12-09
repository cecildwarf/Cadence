"""Batch update: salvage of .m4b files whose moov is hidden
behind a corrupt atom size.

Cecil's "Well Done - Small Medium, Book 3" plays fine in Plex
but ffprobe chokes on it: its moov is intact, hidden behind a
corrupt atom size (the same error a truly moov-less file gives).
The scan now runs a lenient atom scan on that probe failure and,
when moov AND mdat are found, repairs the corrupt size field(s)
in place on a temp copy, verifies the repair by probing plus a
head-and-tail decode (Cecil's own beginning-and-end check), and
then treats the book as a normal fixable book — the repaired
file is placed, the original moves to Processed, never deleted.
Genuinely moov-less files, and files whose moov itself is
damaged, keep the plain damaged card.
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


def _make_m4b(path, title, author, year="", seconds=4):
    """Tone .m4b with real tags."""
    from mutagen.mp4 import MP4
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta_path = path + ".ffmeta"
    build_mod.write_ffmetadata(
        [], meta_path,
        metadata={"title": title, "artist": author,
                  "album_artist": author, "date": year})
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-i", meta_path, "-map", "0:a",
                    "-map_metadata", "1",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)
    os.remove(meta_path)
    audio = MP4(path)
    audio["soaa"] = [batch_mod.author_sort_name(
        batch_mod.canonical_author(author))]
    audio.save()


def _atom_offsets(data):
    """Top-level atoms as (offset, size, tag) by declared size."""
    out = []
    off = 0
    while off + 8 <= len(data):
        size = int.from_bytes(data[off:off + 4], "big")
        tag = data[off + 4:off + 8].decode("latin-1")
        out.append((off, size, tag))
        if size < 8:
            break
        off += size
    return out


def _corrupt_free_size(path):
    """Flip a free atom's size to 0x7FFFFFFF — the moov is intact
    but ffprobe reports 'moov atom not found', exactly like
    Cecil's files."""
    data = bytearray(path.read_bytes())
    for off, size, tag in _atom_offsets(bytes(data)):
        if tag == "free":
            data[off:off + 4] = (0x7FFFFFFF).to_bytes(4, "big")
            path.write_bytes(bytes(data))
            return
    raise AssertionError("no free atom to corrupt")


def _truncate_before_moov(path):
    """Cut the file off just before moov: genuinely moov-less."""
    data = path.read_bytes()
    for off, size, tag in _atom_offsets(data):
        if tag == "moov":
            path.write_bytes(data[:off])
            return
    raise AssertionError("no moov atom")


def _corrupt_size_and_moov(path):
    """Corrupt size AND zero 200 bytes inside the moov itself:
    the moov is found but unusable."""
    data = bytearray(path.read_bytes())
    atoms = _atom_offsets(bytes(data))
    moov_off = next(off for off, _, tag in atoms if tag == "moov")
    for off, size, tag in atoms:
        if tag == "free":
            data[off:off + 4] = (0x7FFFFFFF).to_bytes(4, "big")
    data[moov_off + 8:moov_off + 208] = b"\x00" * 200
    path.write_bytes(bytes(data))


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


# --- Salvage ---------------------------------------------------------------

def test_corrupt_atom_size_salvaged(client, monkeypatch):
    """A good .m4b with a corrupted atom size before moov is
    salvaged: the repaired file lands at the destination (byte-
    identical to the pre-corruption original — the repair patches
    the size in place, it does not rebuild), and the corrupt
    original moves to Processed, never deleted."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    processed = tmp_path / "processed"
    app_mod.SETTINGS["processed_dir"] = str(processed)
    book = out / "Andrew Seiple" / "Wrong" / "Well Done.m4b"
    _make_m4b(book, "Well Done", "Andrew Seiple", year="2020")
    original_bytes = book.read_bytes()
    _corrupt_free_size(book)
    corrupt_bytes = book.read_bytes()
    assert corrupt_bytes != original_bytes
    # Sanity: the corrupt file really does fail like Cecil's.
    with pytest.raises(build_mod.BuildError) as excinfo:
        build_mod.probe(str(book))
    assert "moov atom not found" in str(excinfo.value)
    data = _scan(c)
    assert data["scanned"] == 1
    assert data["problems"] == []
    assert len(data["applied"]) == 1
    dest = out / "Andrew Seiple" / "Well Done" / "Well Done.m4b"
    assert data["applied"][0]["destination"] == str(dest)
    assert dest.exists()
    assert dest.read_bytes() == original_bytes
    info = build_mod.probe(str(dest))
    assert info["duration"] > 0
    tags = batch_mod._tags(str(dest))
    assert tags["title"] == "Well Done"
    assert tags["album_artist"] == "Andrew Seiple"
    assert not book.exists()
    archived = list(processed.rglob("Well Done.m4b"))
    assert len(archived) == 1
    assert archived[0].read_bytes() == corrupt_bytes


def test_truly_moov_less_gets_damaged_card(client, monkeypatch):
    """A file cut off before moov has no salvage: plain damaged
    wording, raw text behind the toggle, file untouched."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Andrew Seiple" / "Truncated" / "Cut Off.m4b"
    _make_m4b(book, "Cut Off", "Andrew Seiple", year="2020")
    _truncate_before_moov(book)
    truncated_bytes = book.read_bytes()
    data = _scan(c)
    assert data["scanned"] == 1
    assert data["applied"] == []
    assert len(data["problems"]) == 1
    problem = data["problems"][0]
    assert problem["reason"] == batch_mod._DAMAGED_PLAIN
    assert "Invalid data found when processing input" in (
        problem.get("technical_detail") or "")
    assert book.exists()
    assert book.read_bytes() == truncated_bytes


def test_corrupt_size_and_damaged_moov_no_salvage(client, monkeypatch):
    """A corrupt size with a damaged moov is not salvageable:
    damaged card, file untouched."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Andrew Seiple" / "Broken" / "Broken.m4b"
    _make_m4b(book, "Broken", "Andrew Seiple", year="2020")
    _corrupt_size_and_moov(book)
    broken_bytes = book.read_bytes()
    data = _scan(c)
    assert data["scanned"] == 1
    assert data["applied"] == []
    assert len(data["problems"]) == 1
    assert data["problems"][0]["reason"] == batch_mod._DAMAGED_PLAIN
    assert book.exists()
    assert book.read_bytes() == broken_bytes


def test_salvaged_file_title_fix_applies(client, monkeypatch):
    """A salvaged file's tag fixes still flow through the normal
    path: the folder hint gives the series position, and the
    placed file carries the prefixed title, mirrored album and
    sort value."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    processed = tmp_path / "processed"
    app_mod.SETTINGS["processed_dir"] = str(processed)
    book = out / "Andrew Seiple" / "Well Done [Small Medium 3]" / "Well Done.m4b"
    _make_m4b(book, "Well Done", "Andrew Seiple", year="2020")
    _corrupt_free_size(book)
    data = _scan(c)
    assert data["problems"] == []
    assert len(data["applied"]) == 1
    dest = data["applied"][0]["destination"]
    assert "Andrew Seiple" in dest
    assert dest.endswith(".m4b")
    tags = batch_mod._tags(dest)
    assert tags["title"] == "[3] Well Done"
    assert tags["album"] == "[3] Well Done"
    assert tags["album_sort"] == "Small Medium - 03"
    assert not book.exists()
    archived = list(processed.rglob("Well Done.m4b"))
    assert len(archived) == 1


# --- Verification ----------------------------------------------------------

def test_verify_playable_rejects_offset_shifted_audio(tmp_path):
    """Removing the 8-byte free atom without fixing the moov's
    chunk offsets leaves a file that probes fine (4.0s) but
    decodes garbage — the head/tail decode check must reject
    it, or a bad repair would be trusted."""
    path = tmp_path / "Shifted.m4b"
    _make_m4b(path, "Shifted", "Ann Author", year="2020")
    data = path.read_bytes()
    atoms = _atom_offsets(data)
    free_off, free_size, _ = next(
        a for a in atoms if a[2] == "free")
    assert free_size == 8
    path.write_bytes(data[:free_off] + data[free_off + 8:])
    info = build_mod.probe(str(path))
    assert info["duration"] > 0  # probes fine — the trap
    with pytest.raises(build_mod.BuildError):
        build_mod.verify_playable(str(path))
