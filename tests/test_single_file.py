"""Single-file intake validation + chapter handling.

Covers: embedded-tag reading (mp3 + m4b), chapter probing and
rewriting, build_m4b's real-chapter list, edition picking by
runtime, and the validate_single_file routes (direct / queue /
review). All HTTP is mocked: unit tests must not touch the network.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import build as build_mod
import metadata as meta_mod
import single_file as single_mod


def _tone_mp3(path: str, seconds: int = 2, freq: int = 440) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency={freq}:duration={seconds}",
                    "-c:a", "libmp3lame", "-b:a", "128k", path],
                   check=True, timeout=120)


def _tone_m4b(path: str, seconds: int = 2) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)


def _m4b_with_chapters(path: str, chapters: list[dict],
                       seconds: int = 4) -> None:
    """Tone m4b whose chapter markers come from an ffmetadata file."""
    meta_path = str(path) + ".ffmeta"
    build_mod.write_ffmetadata(chapters, meta_path)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-i", meta_path, "-map", "0:a", "-map_metadata", "1",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)
    os.remove(meta_path)


def _png_bytes(tmp_path) -> bytes:
    png = tmp_path / "cover.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "color=c=red:s=16x16:d=1", "-frames:v", "1",
                    str(png)], check=True, timeout=120)
    return png.read_bytes()


def _tag_mp3(path: str, png: bytes | None = None) -> None:
    from mutagen.id3 import ID3, TIT2, TPE1, TPE2, APIC
    tags = ID3()
    tags.add(TIT2(encoding=3, text="The Tagged Book"))
    tags.add(TPE1(encoding=3, text="Nina Narrator"))
    tags.add(TPE2(encoding=3, text="Ann Author"))
    if png is not None:
        tags.add(APIC(encoding=3, mime="image/png", type=3,
                      desc="cover", data=png))
    tags.save(path)


def _tag_m4b(path: str, png: bytes) -> None:
    from mutagen.mp4 import MP4, MP4Cover
    audio = MP4(path)
    audio["\xa9nam"] = ["The Tagged Book"]
    audio["aART"] = ["Ann Author"]
    audio["\xa9ART"] = ["Nina Narrator"]
    audio["covr"] = [MP4Cover(png, imageformat=MP4Cover.FORMAT_PNG)]
    audio.save()


def _lookup_record(**overrides):
    rec = {"asin": "B00BW9HUF6", "title": "The Tagged Book",
           "author": "Ann Author", "narrator": "Nina Narrator",
           "series": "", "series_position": "", "genre": "",
           "year": "2020", "description": "", "cover_url": "",
           "chapters": [], "runtime_seconds": 2.0,
           "runtime_minutes": 2.0 / 60, "source": "audnexus"}
    rec.update(overrides)
    return rec


# --- embedded tags ---------------------------------------------------------

def test_read_embedded_mp3(tmp_path):
    path = tmp_path / "book.mp3"
    _tone_mp3(str(path))
    _tag_mp3(str(path), _png_bytes(tmp_path))
    got = single_mod.read_embedded(str(path))
    assert got["title"] == "The Tagged Book"
    assert got["author"] == "Ann Author"
    assert got["narrator"] == "Nina Narrator"
    assert got["has_cover"] is True


def test_read_embedded_m4b(tmp_path):
    path = tmp_path / "book.m4b"
    _tone_m4b(str(path))
    _tag_m4b(str(path), _png_bytes(tmp_path))
    got = single_mod.read_embedded(str(path))
    assert got["title"] == "The Tagged Book"
    assert got["author"] == "Ann Author"
    assert got["narrator"] == "Nina Narrator"
    assert got["has_cover"] is True


def test_read_embedded_untagged(tmp_path):
    path = tmp_path / "plain.mp3"
    _tone_mp3(str(path))
    got = single_mod.read_embedded(str(path))
    assert got["title"] == ""
    assert got["author"] == ""
    assert got["has_cover"] is False


def test_sibling_cover(tmp_path):
    book = tmp_path / "book.mp3"
    _tone_mp3(str(book))
    assert single_mod.find_sibling_cover(str(book)) is None
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_png_bytes(tmp_path))
    assert single_mod.find_sibling_cover(str(book)) == str(cover)


# --- chapters ---------------------------------------------------------------

def test_probe_chapters(tmp_path):
    path = tmp_path / "book.m4b"
    _m4b_with_chapters(str(path), [
        {"title": "Prologue", "duration": 2.0},
        {"title": "Chapter One", "duration": 2.0}])
    got = build_mod.probe_chapters(str(path))
    assert [c["title"] for c in got] == ["Prologue", "Chapter One"]
    assert got[0]["start_sec"] == pytest.approx(0, abs=0.1)
    assert got[1]["start_sec"] == pytest.approx(2.0, abs=0.2)


def test_rewrite_chapters_keeps_tags(tmp_path):
    path = tmp_path / "book.m4b"
    _tone_m4b(str(path), seconds=4)
    _tag_m4b(str(path), _png_bytes(tmp_path))
    dest = tmp_path / "rewritten.m4b"
    result = build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path))
    assert result["chapters"] == 2
    assert result["duration"] == pytest.approx(4.0, abs=0.3)
    got = build_mod.probe_chapters(str(dest))
    assert [c["title"] for c in got] == ["Prologue", "Chapter One"]
    assert build_mod.probe_format_tags(str(dest)).get("title") == \
        "The Tagged Book"


def test_build_m4b_uses_real_chapters(tmp_path):
    src = tmp_path / "book.mp3"
    _tone_mp3(str(src), seconds=4)
    out = tmp_path / "out.m4b"
    build_mod.build_m4b(
        [{"path": str(src), "duration": 4.0, "codec": "mp3",
          "sample_rate": 44100, "chapter_title": "Chapter 1"}],
        {"title": "Book", "author": "Author"}, str(out), str(tmp_path),
        chapters=[{"title": "Prologue", "duration": 2.0},
                  {"title": "Chapter One", "duration": 2.0}])
    got = build_mod.probe_chapters(str(out))
    assert [c["title"] for c in got] == ["Prologue", "Chapter One"]


def test_build_m4b_falls_back_without_chapters(tmp_path):
    src = tmp_path / "book.mp3"
    _tone_mp3(str(src), seconds=2)
    out = tmp_path / "out.m4b"
    build_mod.build_m4b(
        [{"path": str(src), "duration": 2.0, "codec": "mp3",
          "sample_rate": 44100, "chapter_title": "Chapter 1"}],
        {"title": "Book", "author": "Author"}, str(out), str(tmp_path))
    got = build_mod.probe_chapters(str(out))
    assert [c["title"] for c in got] == ["Chapter 1"]


# --- edition picking ---------------------------------------------------------

def _cand(narrator: str, runtime: float, n_chapters: int = 0):
    return {"narrator": narrator, "runtime_seconds": runtime,
            "chapters": [{"title": f"C{i}"} for i in range(n_chapters)]}


def test_pick_best_edition_by_runtime():
    cands = [_cand("A", 3600), _cand("B", 5400), _cand("C", 7200)]
    assert meta_mod.pick_best_edition(cands, 3590)["narrator"] == "A"
    assert meta_mod.pick_best_edition(cands, 5450)["narrator"] == "B"


def test_pick_best_edition_rejects_all_too_far():
    cands = [_cand("A", 3600), _cand("B", 5400)]
    assert meta_mod.pick_best_edition(cands, 10000) is None


def test_pick_best_edition_file_count_tiebreak():
    cands = [_cand("A", 3600, 10), _cand("B", 3600, 3)]
    assert meta_mod.pick_best_edition(cands, 3600, file_count=3)["narrator"] == "B"


# --- chapter choice -----------------------------------------------------------

def test_choose_build_chapters():
    meta_chs = [{"title": "Prologue", "start": 0, "length": 2000,
                 "start_sec": 0, "length_sec": 2.0},
                {"title": "One", "start": 2000, "length": 2000,
                 "start_sec": 2.0, "length_sec": 2.0}]
    embedded = [{"title": "Chapter 1", "start_sec": 0, "length_sec": 4.0}]
    # Embedded chapters always win, even when the metadata list fits.
    got = single_mod.choose_build_chapters(meta_chs, embedded, 4.0)
    assert got == embedded
    got = single_mod.choose_build_chapters(meta_chs, embedded, 40.0)
    assert got == embedded
    # No embedded chapters -> the metadata list is used when it fits.
    got = single_mod.choose_build_chapters(meta_chs, [], 4.0)
    assert [c["title"] for c in got] == ["Prologue", "One"]
    # Metadata list does not fit the file and there is nothing else.
    assert single_mod.choose_build_chapters(meta_chs, [], 40.0) is None
    assert single_mod.choose_build_chapters([], [], 4.0) is None


def test_chapter_update():
    meta_chs = [{"title": "Prologue", "start": 0, "length": 2000,
                 "start_sec": 0, "length_sec": 2.0},
                {"title": "One", "start": 2000, "length": 2000,
                 "start_sec": 2.0, "length_sec": 2.0}]
    embedded = [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
                {"title": "One", "start_sec": 2.0, "length_sec": 2.0}]
    assert single_mod.chapter_update(meta_chs, embedded, 4.0) is None
    # Embedded chapters are never replaced, even by a fitting list.
    other = [{"title": "Chapter 1", "start_sec": 0, "length_sec": 4.0}]
    assert single_mod.chapter_update(meta_chs, other, 4.0) is None
    # No embedded chapters -> the metadata list is written.
    got = single_mod.chapter_update(meta_chs, [], 4.0)
    assert [c["title"] for c in got] == ["Prologue", "One"]
    assert single_mod.chapter_update([], [], 4.0) is None


# --- validation routes ---------------------------------------------------------

def _no_lookup(monkeypatch):
    monkeypatch.setattr(meta_mod, "fetch_by_asin",
                        lambda asin, url="": (_ for _ in ()).throw(
                            ValueError("no ASIN match")))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: (_ for _ in ()).throw(
                            ValueError("no search match")))


def test_validate_direct_complete_m4b(tmp_path, monkeypatch):
    path = tmp_path / "book.m4b"
    _tone_m4b(str(path))
    _tag_m4b(str(path), _png_bytes(tmp_path))
    monkeypatch.setattr(meta_mod, "search_best",
                        lambda *a, **k: _lookup_record())
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "direct"
    assert got["issues"] == []
    assert got["metadata"]["narrator"] == "Nina Narrator"
    assert got["cover_source"] == "embedded"


def test_validate_queue_tagged_mp3(tmp_path, monkeypatch):
    path = tmp_path / "book.mp3"
    _tone_mp3(str(path))
    _tag_mp3(str(path), _png_bytes(tmp_path))
    _no_lookup(monkeypatch)
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "auto_queue"
    assert got["issues"] == []
    assert got["metadata"]["title"] == "The Tagged Book"


def test_validate_review_missing_metadata(tmp_path, monkeypatch):
    path = tmp_path / "mystery.mp3"
    _tone_mp3(str(path))
    _no_lookup(monkeypatch)
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert any("title" in i.lower() for i in got["issues"])
    assert any("author" in i.lower() for i in got["issues"])


def test_validate_review_runtime_mismatch(tmp_path, monkeypatch):
    path = tmp_path / "Test Book_B00BW9HUF6.mp3"
    _tone_mp3(str(path), seconds=2)
    _tag_mp3(str(path), _png_bytes(tmp_path))
    monkeypatch.setattr(meta_mod, "fetch_by_asin",
                        lambda asin, url="": _lookup_record(
                            runtime_seconds=36000.0))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "review"
    assert got["metadata"]["narrator"] == "Nina Narrator"  # embedded kept
    assert any("wrong edition" in i for i in got["issues"])


def test_validate_lookup_narrator_best_effort(tmp_path, monkeypatch):
    path = tmp_path / "book.mp3"
    _tone_mp3(str(path))
    _tag_mp3(str(path))  # tags, but no embedded cover — cover comes from lookup
    monkeypatch.setattr(
        meta_mod, "search_best",
        lambda *a, **k: _lookup_record(
            narrator="Gerard Doyle",
            cover_url="https://example.invalid/cover.jpg",
            chapters=[{"title": "Prologue", "start": 0, "length": 1000,
                       "start_sec": 0, "length_sec": 1.0},
                      {"title": "One", "start": 1000, "length": 1000,
                       "start_sec": 1.0, "length_sec": 1.0}]))
    got = single_mod.validate_single_file(str(path))
    assert got["route"] == "auto_queue"  # mp3: converts, narrator is a bonus
    assert got["metadata"]["narrator"] == "Gerard Doyle"
    assert got["cover_source"] == "lookup"
    assert len(got["metadata"]["chapters"]) == 2
