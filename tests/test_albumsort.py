"""ALBUMSORT + companion series atoms.

ALBUMSORT is "{series name} - {NN}" — the series position
zero-padded to two digits ("Septimus Heap - 07") so books 1-9
sort before book 10. The title tag keeps the plain number
("[7] Fyre", never "[07]"). Companion atoms ride along:
grouping ("Septimus Heap, Book 7") and the Audible-style
SERIES / SERIES-PART freeform atoms. ffmpeg cannot write
album_sort (verified: -metadata album_sort and an ffmetadata
album_sort are both dropped on a stream copy — only grouping
survives ffmpeg), so all four go on via mutagen and are
verified by reading them back with ffprobe. The movement
atoms (©mvn/©mvi/©mvc) are NOT written: mutagen writes them,
but ffprobe never reports them, so Cadence could not verify
they stuck.

Covers the sort helper (padded ints, decimals, missing name /
position), the build path (real ffmpeg: the finished .m4b's
tags carry ALBUMSORT + atoms with exact values), and the
chapter-rewrite / title-retag paths (new atoms written, the
file's own atoms carried over when no series info is given).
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


def _set_atoms(path, atoms):
    from mutagen.mp4 import MP4
    audio = MP4(str(path))
    for key, values in atoms.items():
        audio[key] = values
    audio.save()


# --- helper ------------------------------------------------------------

def test_sort_value_pads_single_digit():
    assert build_mod.series_sort_value("Septimus Heap", 7) == \
        "Septimus Heap - 07"


def test_sort_value_string_and_float_positions():
    assert build_mod.series_sort_value("Septimus Heap", "7") == \
        "Septimus Heap - 07"
    assert build_mod.series_sort_value("Septimus Heap", 7.0) == \
        "Septimus Heap - 07"
    assert build_mod.series_sort_value("Septimus Heap", "7.0") == \
        "Septimus Heap - 07"


def test_sort_value_double_digit_unpadded():
    assert build_mod.series_sort_value("Horus Heresy", 10) == \
        "Horus Heresy - 10"
    assert build_mod.series_sort_value("Horus Heresy", 12) == \
        "Horus Heresy - 12"


def test_sort_value_triple_digit_untouched():
    assert build_mod.series_sort_value("Long Series", 100) == \
        "Long Series - 100"


def test_sort_value_decimal_not_padded():
    assert build_mod.series_sort_value("Septimus Heap", 1.5) == \
        "Septimus Heap - 1.5"
    assert build_mod.series_sort_value("Septimus Heap", "1.5") == \
        "Septimus Heap - 1.5"


def test_sort_value_requires_both_name_and_position():
    assert build_mod.series_sort_value("", 7) is None
    assert build_mod.series_sort_value("   ", 7) is None
    assert build_mod.series_sort_value(None, 7) is None
    assert build_mod.series_sort_value("Septimus Heap", None) is None
    assert build_mod.series_sort_value("Septimus Heap", "") is None
    assert build_mod.series_sort_value(None, None) is None


def test_sort_value_rejects_junk_positions():
    assert build_mod.series_sort_value("Septimus Heap", "N/A") is None
    assert build_mod.series_sort_value("Septimus Heap", "seven") is None
    assert build_mod.series_sort_value("Septimus Heap", -1) is None


def test_sort_value_strips_name():
    assert build_mod.series_sort_value("  Septimus Heap  ", 7) == \
        "Septimus Heap - 07"


def test_grouping_value_book_form():
    assert build_mod.series_grouping_value("Septimus Heap", 7) == \
        "Septimus Heap, Book 7"
    assert build_mod.series_grouping_value("Septimus Heap", 1.5) == \
        "Septimus Heap, Book 1.5"


def test_grouping_value_requires_both():
    assert build_mod.series_grouping_value("", 7) is None
    assert build_mod.series_grouping_value("Septimus Heap", None) is None


def test_series_atoms_all_four_keys():
    atoms = build_mod.series_atoms("Septimus Heap", 7)
    assert atoms["soal"] == ["Septimus Heap - 07"]
    assert atoms["©grp"] == ["Septimus Heap, Book 7"]
    assert atoms["----:com.apple.iTunes:SERIES"] == [b"Septimus Heap"]
    assert atoms["----:com.apple.iTunes:SERIES-PART"] == [b"7"]


def test_series_atoms_empty_without_series_info():
    assert build_mod.series_atoms("", 7) == {}
    assert build_mod.series_atoms("Septimus Heap", None) == {}
    assert build_mod.series_atoms(None, None) == {}


def test_series_atoms_decimal_position():
    atoms = build_mod.series_atoms("Septimus Heap", 1.5)
    assert atoms["soal"] == ["Septimus Heap - 1.5"]
    assert atoms["----:com.apple.iTunes:SERIES-PART"] == [b"1.5"]


# --- build path (real ffmpeg) ------------------------------------------

def _build(tmp_path, series, position, title="Fyre"):
    src = tmp_path / "book.mp3"
    _tone_mp3(str(src), seconds=2)
    out = tmp_path / "out.m4b"
    build_mod.build_m4b(
        [{"path": str(src), "duration": 2.0, "codec": "mp3",
          "sample_rate": 44100, "chapter_title": "Chapter 1"}],
        {"title": title, "author": "Angie Sage",
         "series": series, "series_position": position},
        str(out), str(tmp_path))
    return build_mod.probe_format_tags(str(out))


def test_build_m4b_writes_albumsort_and_atoms(tmp_path):
    tags = _build(tmp_path, "Septimus Heap", "7")
    assert tags.get("title") == "[7] Fyre"
    assert tags.get("album") == "[7] Fyre"
    assert tags.get("sort_album") == "Septimus Heap - 07"
    assert tags.get("grouping") == "Septimus Heap, Book 7"
    assert tags.get("SERIES") == "Septimus Heap"
    assert tags.get("SERIES-PART") == "7"


def test_build_m4b_pads_double_digit_series(tmp_path):
    tags = _build(tmp_path, "Horus Heresy", 12, title="Galaxy in Flames")
    assert tags.get("title") == "[12] Galaxy in Flames"
    assert tags.get("sort_album") == "Horus Heresy - 12"


def test_build_m4b_decimal_position(tmp_path):
    tags = _build(tmp_path, "Septimus Heap", 1.5, title="Novella")
    assert tags.get("title") == "[1.5] Novella"
    assert tags.get("sort_album") == "Septimus Heap - 1.5"
    assert tags.get("SERIES-PART") == "1.5"


def test_build_m4b_no_series_no_sort_atoms(tmp_path):
    tags = _build(tmp_path, "", "")
    assert tags.get("title") == "Fyre"
    assert "sort_album" not in tags
    assert "grouping" not in tags
    assert "SERIES" not in tags
    assert "SERIES-PART" not in tags


def test_build_m4b_position_without_name_writes_nothing(tmp_path):
    tags = _build(tmp_path, "", "7")
    assert tags.get("title") == "[7] Fyre"
    assert "sort_album" not in tags


# --- chapter-rewrite path ----------------------------------------------

def test_rewrite_chapters_writes_series_atoms(tmp_path):
    path = tmp_path / "book.m4b"
    _tagged_m4b(str(path), "The Tagged Book")
    dest = tmp_path / "rewritten.m4b"
    build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path), series_position="7",
        series_name="Septimus Heap")
    tags = build_mod.probe_format_tags(str(dest))
    assert tags.get("title") == "[7] The Tagged Book"
    assert tags.get("album") == "[7] The Tagged Book"
    assert tags.get("sort_album") == "Septimus Heap - 07"
    assert tags.get("grouping") == "Septimus Heap, Book 7"
    assert tags.get("SERIES") == "Septimus Heap"
    assert tags.get("SERIES-PART") == "7"


def test_rewrite_chapters_mirrors_album_with_series_position(tmp_path):
    # A bare album on the source is replaced by the prefixed
    # title, same as the title tag itself.
    from mutagen.mp4 import MP4
    path = tmp_path / "book.m4b"
    _tagged_m4b(str(path), "The Tagged Book")
    audio = MP4(str(path))
    audio["©alb"] = ["The Tagged Book"]
    audio.save()
    dest = tmp_path / "rewritten.m4b"
    build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path), series_position="7",
        series_name="Septimus Heap")
    tags = build_mod.probe_format_tags(str(dest))
    assert tags.get("title") == "[7] The Tagged Book"
    assert tags.get("album") == "[7] The Tagged Book"


def test_rewrite_chapters_keeps_original_album_without_series(tmp_path):
    # No series info: the file's own album rides through the
    # rewrite untouched, like its title.
    from mutagen.mp4 import MP4
    path = tmp_path / "book.m4b"
    _tagged_m4b(str(path), "The Tagged Book")
    audio = MP4(str(path))
    audio["©alb"] = ["The Tagged Book"]
    audio.save()
    dest = tmp_path / "rewritten.m4b"
    build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path))
    tags = build_mod.probe_format_tags(str(dest))
    assert tags.get("title") == "The Tagged Book"
    assert tags.get("album") == "The Tagged Book"


def test_rewrite_chapters_carries_over_existing_atoms(tmp_path):
    # No series info: the file's own soal/soaa/SERIES must survive
    # the rewrite — the ffmetadata route drops them on its own.
    path = tmp_path / "book.m4b"
    _tagged_m4b(str(path), "The Tagged Book")
    _set_atoms(path, {
        "soal": ["Septimus Heap - 07"],
        "soaa": ["Sage, Angie"],
        "----:com.apple.iTunes:SERIES": [b"Septimus Heap"],
    })
    dest = tmp_path / "rewritten.m4b"
    build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path))
    tags = build_mod.probe_format_tags(str(dest))
    assert tags.get("title") == "The Tagged Book"
    assert tags.get("sort_album") == "Septimus Heap - 07"
    assert tags.get("sort_album_artist") == "Sage, Angie"
    assert tags.get("SERIES") == "Septimus Heap"


def test_rewrite_chapters_position_without_name_keeps_existing(tmp_path):
    # Position alone still prefixes the title, but writes no new
    # ALBUMSORT — the existing one is left alone.
    path = tmp_path / "book.m4b"
    _tagged_m4b(str(path), "The Tagged Book")
    _set_atoms(path, {"soal": ["Old Series - 03"]})
    dest = tmp_path / "rewritten.m4b"
    build_mod.rewrite_chapters(
        str(path),
        [{"title": "Prologue", "start_sec": 0, "length_sec": 2.0},
         {"title": "Chapter One", "start_sec": 2.0, "length_sec": 2.0}],
        str(dest), str(tmp_path), series_position="7")
    tags = build_mod.probe_format_tags(str(dest))
    assert tags.get("title") == "[7] The Tagged Book"
    assert tags.get("sort_album") == "Old Series - 03"


# --- title-retag path ----------------------------------------------------

def test_retitle_writes_new_albumsort_and_atoms(tmp_path):
    src = tmp_path / "book.m4b"
    _tagged_m4b(str(src), "Flyte")
    staging = str(tmp_path / "retitled.m4b")
    build_mod.rewrite_title_tag(
        str(src), "[2] Flyte", staging, str(tmp_path),
        series_name="Septimus Heap", series_position="2")
    tags = build_mod.probe_format_tags(staging)
    assert tags["title"] == "[2] Flyte"
    assert tags["sort_album"] == "Septimus Heap - 02"
    assert tags["grouping"] == "Septimus Heap, Book 2"
    assert tags["SERIES"] == "Septimus Heap"
    assert tags["SERIES-PART"] == "2"


def test_retitle_album_sort_param_replaces_stale_value(tmp_path):
    src = tmp_path / "book.m4b"
    _tagged_m4b(str(src), "Flyte")
    _set_atoms(src, {"soal": ["Septimus Heap - 2"]})
    staging = str(tmp_path / "retitled.m4b")
    build_mod.rewrite_title_tag(
        str(src), "[2] Flyte", staging, str(tmp_path),
        album_sort="Septimus Heap - 02")
    tags = build_mod.probe_format_tags(staging)
    assert tags["sort_album"] == "Septimus Heap - 02"


def test_retitle_series_atoms_win_over_carried_atoms(tmp_path):
    src = tmp_path / "book.m4b"
    _tagged_m4b(str(src), "Flyte")
    _set_atoms(src, {
        "soal": ["Wrong Series - 09"],
        "©grp": ["Wrong Series, Book 9"],
        "----:com.apple.iTunes:SERIES": [b"Wrong Series"],
        "----:com.apple.iTunes:SERIES-PART": [b"9"],
    })
    staging = str(tmp_path / "retitled.m4b")
    build_mod.rewrite_title_tag(
        str(src), "[2] Flyte", staging, str(tmp_path),
        series_name="Septimus Heap", series_position="2")
    tags = build_mod.probe_format_tags(staging)
    assert tags["sort_album"] == "Septimus Heap - 02"
    assert tags["grouping"] == "Septimus Heap, Book 2"
    assert tags["SERIES"] == "Septimus Heap"
    assert tags["SERIES-PART"] == "2"


def test_retitle_without_series_keeps_companion_atoms(tmp_path):
    src = tmp_path / "book.m4b"
    _tagged_m4b(str(src), "Flyte")
    _set_atoms(src, {
        "soal": ["Septimus Heap - 02"],
        "©grp": ["Septimus Heap, Book 2"],
        "----:com.apple.iTunes:SERIES": [b"Septimus Heap"],
        "----:com.apple.iTunes:SERIES-PART": [b"2"],
    })
    staging = str(tmp_path / "retitled.m4b")
    build_mod.rewrite_title_tag(str(src), "[2] Flyte", staging,
                                str(tmp_path))
    tags = build_mod.probe_format_tags(staging)
    assert tags["sort_album"] == "Septimus Heap - 02"
    assert tags["grouping"] == "Septimus Heap, Book 2"
    assert tags["SERIES"] == "Septimus Heap"
    assert tags["SERIES-PART"] == "2"
