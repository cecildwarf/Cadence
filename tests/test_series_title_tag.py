"""Series title-tag prefix: a book with a known series position
is tagged "[N] Title" — position number only, no series name.

Covers the series_title_tag helper (position present/absent, int /
float / string positions, already-prefixed titles, no series info),
the build path (the finished .m4b's title tag carries the prefix
when a position is known, plain title when it isn't), and the
chapter-rewrite path used by direct-place.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import build as build_mod


def _tone_mp3(path: str, seconds: int = 2) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "libmp3lame", "-b:a", "128k", path],
                   check=True, timeout=120)


def _tagged_m4b(path: str, title: str, seconds: int = 4) -> None:
    """Tone m4b carrying a title tag (and no chapters)."""
    meta_path = str(path) + ".ffmeta"
    build_mod.write_ffmetadata([], meta_path,
                               metadata={"title": title,
                                         "artist": "Nina Narrator"})
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-i", meta_path, "-map", "0:a", "-map_metadata", "1",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)
    os.remove(meta_path)


# --- helper ------------------------------------------------------------

def test_prefix_int_position():
    assert build_mod.series_title_tag("Fyre", 7) == "[7] Fyre"


def test_prefix_string_position():
    assert build_mod.series_title_tag("Fyre", "7") == "[7] Fyre"


def test_prefix_float_whole_position():
    assert build_mod.series_title_tag("Fyre", 7.0) == "[7] Fyre"
    assert build_mod.series_title_tag("Fyre", "7.0") == "[7] Fyre"


def test_prefix_decimal_position():
    assert build_mod.series_title_tag("Fyre", 1.5) == "[1.5] Fyre"
    assert build_mod.series_title_tag("Fyre", "1.5") == "[1.5] Fyre"


def test_no_prefix_without_position():
    assert build_mod.series_title_tag("Fyre", None) == "Fyre"
    assert build_mod.series_title_tag("Fyre", "") == "Fyre"
    assert build_mod.series_title_tag("Fyre", "   ") == "Fyre"


def test_no_prefix_unparseable_position():
    assert build_mod.series_title_tag("Fyre", "N/A") == "Fyre"
    assert build_mod.series_title_tag("Fyre", "seven") == "Fyre"
    assert build_mod.series_title_tag("Fyre", -1) == "Fyre"


def test_no_prefix_without_series_info():
    # No series at all — the plain title stands.
    assert build_mod.series_title_tag("Fyre", None) == "Fyre"


def test_already_prefixed_same_position_left_alone():
    assert build_mod.series_title_tag("[7] Fyre", 7) == "[7] Fyre"
    assert build_mod.series_title_tag("[7] Fyre", "7") == "[7] Fyre"
    assert build_mod.series_title_tag("[7.0] Fyre", 7) == "[7.0] Fyre"


def test_stale_prefix_replaced_not_stacked():
    assert build_mod.series_title_tag("[3] Fyre", 7) == "[7] Fyre"


def test_empty_title_never_prefixed():
    assert build_mod.series_title_tag("", 7) == ""
    assert build_mod.series_title_tag("   ", 7) == "   "


# --- build path ----------------------------------------------------------

def test_build_m4b_prefixes_title_with_series_position(tmp_path):
    src = tmp_path / "book.mp3"
    _tone_mp3(str(src), seconds=2)
    out = tmp_path / "out.m4b"
    build_mod.build_m4b(
        [{"path": str(src), "duration": 2.0, "codec": "mp3",
          "sample_rate": 44100, "chapter_title": "Chapter 1"}],
        {"title": "Fyre", "author": "Angie Sage",
         "series": "Septimus Heap", "series_position": "7"},
        str(out), str(tmp_path))
    tags = build_mod.probe_format_tags(str(out))
    assert tags.get("title") == "[7] Fyre"
    assert tags.get("album") == "[7] Fyre"


def test_build_m4b_plain_title_without_position(tmp_path):
    src = tmp_path / "book.mp3"
    _tone_mp3(str(src), seconds=2)
    out = tmp_path / "out.m4b"
    build_mod.build_m4b(
        [{"path": str(src), "duration": 2.0, "codec": "mp3",
          "sample_rate": 44100, "chapter_title": "Chapter 1"}],
        {"title": "Fyre", "author": "Angie Sage",
         "series": "Septimus Heap", "series_position": ""},
        str(out), str(tmp_path))
    tags = build_mod.probe_format_tags(str(out))
    assert tags.get("title") == "Fyre"
    assert tags.get("album") == "Fyre"


def test_build_m4b_no_double_prefix(tmp_path):
    src = tmp_path / "book.mp3"
    _tone_mp3(str(src), seconds=2)
    out = tmp_path / "out.m4b"
    build_mod.build_m4b(
        [{"path": str(src), "duration": 2.0, "codec": "mp3",
          "sample_rate": 44100, "chapter_title": "Chapter 1"}],
        {"title": "[7] Fyre", "author": "Angie Sage",
         "series": "Septimus Heap", "series_position": "7"},
        str(out), str(tmp_path))
    tags = build_mod.probe_format_tags(str(out))
    assert tags.get("title") == "[7] Fyre"


# --- chapter-rewrite path (direct-place) -----------------------------------

def test_rewrite_chapters_applies_series_prefix(tmp_path):
    path = tmp_path / "book.m4b"
    _tagged_m4b(str(path), "The Tagged Book")
    dest = tmp_path / "rewritten.m4b"
    build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path), series_position="7")
    assert build_mod.probe_format_tags(str(dest)).get("title") == \
        "[7] The Tagged Book"


def test_rewrite_chapters_no_prefix_without_position(tmp_path):
    path = tmp_path / "book.m4b"
    _tagged_m4b(str(path), "The Tagged Book")
    dest = tmp_path / "rewritten.m4b"
    build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path))
    assert build_mod.probe_format_tags(str(dest)).get("title") == \
        "The Tagged Book"
