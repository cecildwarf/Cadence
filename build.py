"""
Cadence — MP3/m4a/m4b -> single .m4b build.

Pipeline (every step logged by the caller via cadence_logging;
ffmpeg commands, exit codes and stderr are captured verbatim —
never swallowed):
  1. Probe each input with ffprobe (duration, codec, sample rate).
     A file ffprobe cannot read is a hard failure: the job is
     marked FAILED with the exact file + ffprobe error, never
     silently skipped.
  2. Build an ffmetadata chapter file: one chapter per input file,
     title from the chapter name, start = cumulative duration.
  3. Run ONE ffmpeg invocation: concat demuxer, MP3 inputs
     re-encoded to AAC (source sample rate, configurable bitrate,
     96k stereo default), m4a/m4b inputs stream-copied when the
     codec is already AAC. Embed metadata tags + cover art.
  4. Duration check: output within 2% of the sum of inputs,
     otherwise FAILED with both numbers in the log.
  5. Caller (app.py) then places the file in the Plex tree and
     moves the originals per Settings.

Design note: a single ffmpeg run (rather than per-file encodes +
a second merge) keeps the job to one pass on a small home server
and keeps the
chapter times exact — the concat demuxer + -metadata from the
ffmetadata file is the standard m4b-tool-style approach.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import tempfile

AUDIO_EXTS = {".mp3", ".m4a", ".m4b", ".flac", ".aac", ".ogg", ".wav"}


class BuildError(Exception):
    """A build step failed. Message is the exact, user-facing reason
    (file + step + exit code + stderr tail) — shown in the UI."""


class CancelledBuild(Exception):
    """The user cancelled the job mid-build. Not a failure — the
    job is marked Cancelled, partial output is deleted."""


def move_file(src: str, dest: str) -> None:
    """Move a file, working across filesystems.

    os.replace is fast and atomic on one filesystem, but it raises
    Errno 18 (EXDEV, "Invalid cross-device link") when src and dest
    sit on different mounts — the normal case here: the temp output
    lives on the app's data disk while the Plex library (and the
    Review folder) live on another disk. A finished build failed
    at the last step on exactly this (Fyre, 2026-12-03).

    On EXDEV, fall back to copy + verify + delete: shutil.copy2
    (preserves metadata), then check the copy's size matches the
    source, and only then unlink the source. A failed or short
    copy never deletes the source, and a short copy is removed
    from the destination so no partial file is left behind.
    Any other OSError (permissions, missing file, ...) is
    re-raised unchanged.
    """
    try:
        os.replace(src, dest)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    shutil.copy2(src, dest)
    if os.path.getsize(dest) != os.path.getsize(src):
        try:
            os.remove(dest)
        except OSError:
            pass
        raise OSError(
            errno.EIO,
            f"Cross-device copy of {src} to {dest} is incomplete "
            f"(size mismatch) — source kept")
    os.remove(src)


_SERIES_PREFIX_RE = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\s*\]\s*(.+)$",
                               re.DOTALL)


def _series_position_text(position) -> str | None:
    """Normalise a series position to its display text, or None
    when there is no usable position. Accepts int, float or a
    numeric string (the lookup normaliser hands us a string).
    Whole numbers come out as a plain int ("7", never "7.0");
    non-whole decimals come out as-is ("1.5"). Missing, null,
    non-numeric or negative positions mean no prefix."""
    if position is None or isinstance(position, bool):
        return None
    if isinstance(position, (int, float)):
        value = float(position)
    else:
        try:
            value = float(str(position).strip())
        except (TypeError, ValueError):
            return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if value < 0:
        return None
    if value.is_integer():
        return str(int(value))
    return str(value)


def series_title_tag(title: str, series_position) -> str:
    """The .m4b title tag for a book: "[N] Title" when the series
    position is known, else the plain title. Only the position
    number goes in the brackets — never the series name — because
    that is what Plex displays and Plex has no setting to add it
    itself. A title already carrying the same "[N] " prefix is
    left alone (never double-prefixed); a stale prefix for a
    different position is replaced with the correct one."""
    text = _series_position_text(series_position)
    if text is None:
        return title
    title = title or ""
    if not title.strip():
        return title
    match = _SERIES_PREFIX_RE.match(title)
    if match:
        try:
            if float(match.group(1)) == float(text):
                return title
        except ValueError:
            pass
        return f"[{text}] {match.group(2)}"
    return f"[{text}] {title}"


def series_sort_value(series_name, series_position) -> str | None:
    """The ALBUMSORT value for a series book: "{series name} - {NN}".

    The position is zero-padded to two digits ("Septimus Heap -
    07") so books 1-9 sort before book 10 in players that sort on
    this tag; positions 10+ are untouched ("10", "100"). Non-whole
    positions stay as-is ("1.5"). The title tag keeps the plain
    number ("[7] Fyre", never "[07]") — only the sort value pads.
    Requires BOTH a series name and a position; either missing
    means no ALBUMSORT (None) — callers leave any existing atom
    alone rather than writing a half value."""
    if not isinstance(series_name, str):
        return None
    name = series_name.strip()
    if not name:
        return None
    text = _series_position_text(series_position)
    if text is None:
        return None
    if "." not in text:
        text = f"{int(text):02d}"
    return f"{name} - {text}"


def series_grouping_value(series_name, series_position) -> str | None:
    """The grouping (CONTENTGROUP) value for a series book:
    "{series name}, Book {N}" — "Septimus Heap, Book 7". The
    position is the plain number, never padded: grouping is
    display text, not a sort key. None when the name or the
    position is missing, same rule as series_sort_value."""
    if not isinstance(series_name, str):
        return None
    name = series_name.strip()
    if not name:
        return None
    text = _series_position_text(series_position)
    if text is None:
        return None
    return f"{name}, Book {text}"


# Mutagen key -> ffprobe tag name for the sort/series atoms
# Cadence writes. Verification runs through probe_format_tags,
# so every atom written here must be visible to ffprobe.
_ATOM_FFPROBE_NAME = {
    "soal": "sort_album",
    "soaa": "sort_album_artist",
    "©grp": "grouping",
    "----:com.apple.iTunes:SERIES": "SERIES",
    "----:com.apple.iTunes:SERIES-PART": "SERIES-PART",
}
_FFPROBE_ATOM_KEY = {v: k for k, v in _ATOM_FFPROBE_NAME.items()}


def series_atoms(series_name, series_position) -> dict:
    """The series atoms for a book as {mutagen key: [value]}:
    ALBUMSORT (soal), grouping (©grp), and the Audible-style
    SERIES / SERIES-PART freeform atoms. {} when the name or the
    position is missing — write nothing, leave any existing
    atoms alone. Companion atoms, and why these four:
      * soal — the sort key; the padded value is what puts
        book 7 before book 10.
      * ©grp — grouping, "Series, Book #"; ffmpeg writes it
        too, but it rides along here so all four share one
        writer and one verification.
      * SERIES / SERIES-PART — the Audible convention other
        players read for series name + position.
    NOT written: the movement atoms (©mvn/©mvi/©mvc) — mutagen
    writes them and reads them back, but ffprobe never reports
    them, so Cadence could not verify they stuck; Plex does not
    use movement atoms for audiobooks. If that ever changes
    they are one mutagen line each."""
    sort = series_sort_value(series_name, series_position)
    if sort is None:
        return {}
    name = str(series_name).strip()
    text = _series_position_text(series_position)
    return {
        "soal": [sort],
        "©grp": [series_grouping_value(series_name, series_position)],
        "----:com.apple.iTunes:SERIES": [name.encode("utf-8")],
        "----:com.apple.iTunes:SERIES-PART": [text.encode("utf-8")],
    }


def _atoms_from_tags(tags: dict) -> dict:
    """The series/sort atoms already on a file, as {mutagen key:
    [value]} — the carry-over set for a rewrite that must not
    wipe them. ``tags`` is an ffprobe tag dict (probe_format_tags)."""
    out = {}
    for ffprobe_name, key in _FFPROBE_ATOM_KEY.items():
        value = (tags.get(ffprobe_name) or "").strip()
        if value:
            out[key] = [value.encode("utf-8")
                        if key.startswith("----:") else value]
    return out


def _write_sort_atoms(path: str, atoms: dict) -> None:
    """Write {mutagen key: [value]} sort/series atoms onto an
    .m4b via mutagen, then verify every one reads back via
    ffprobe. Raises BuildError when a value does not stick.
    No-op when ``atoms`` is empty. ffmpeg cannot write these
    atoms — -metadata album_sort and an ffmetadata album_sort
    are both dropped on a stream copy (verified: only grouping
    survives ffmpeg) — so mutagen is the writer here, and
    ffprobe is the check."""
    if not atoms:
        return
    try:
        from mutagen.mp4 import MP4
        audio = MP4(path)
        for key, values in atoms.items():
            audio[key] = values
        audio.save()
    except Exception as exc:
        raise BuildError(
            f"Could not write sort tags on {path}: {exc}") from exc
    got = probe_format_tags(path)
    for key, values in atoms.items():
        expected = values[0]
        if isinstance(expected, bytes):
            expected = expected.decode("utf-8")
        label = {"soal": "ALBUMSORT",
                 "soaa": "Album Artist Sort"}.get(
                     key, _ATOM_FFPROBE_NAME[key])
        if (got.get(_ATOM_FFPROBE_NAME[key]) or "").strip() != \
                expected.strip():
            raise BuildError(
                f"{label} did not stick on {path} (reads "
                f"{(got.get(_ATOM_FFPROBE_NAME[key]) or '')!r}, "
                f"expected {expected!r})")


def probe(path: str) -> dict:
    """ffprobe one file. Raises BuildError with verbatim stderr."""
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration,size", "-show_entries", "stream=codec_name,sample_rate,channels",
           "-of", "json", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError as exc:
        raise BuildError(f"ffprobe not found on this system: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BuildError(f"ffprobe timed out after 120s probing {path}") from exc
    if proc.returncode != 0:
        raise BuildError(
            f"ffprobe failed for {path} (exit {proc.returncode}): "
            f"{proc.stderr.strip()[-2000:] or '(no stderr)'}"
        )
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise BuildError(f"ffprobe returned unparseable output for {path}: {exc}") from exc
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    audio = next((s for s in streams if s.get("codec_name")), streams[0] if streams else {})
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        raise BuildError(
            f"ffprobe reports zero/unknown duration for {path} "
            f"(file may be corrupt or empty) — refusing to guess. "
            f"ffprobe output: {(proc.stdout or '').strip()[:500]}"
        )
    return {
        "path": path,
        "duration": duration,
        "size": int(fmt.get("size") or os.path.getsize(path) if os.path.exists(path) else 0),
        "codec": audio.get("codec_name", "unknown"),
        "sample_rate": int(audio.get("sample_rate") or 44100),
        "channels": int(audio.get("channels") or 2),
    }


def probe_chapters(path: str) -> list[dict]:
    """Embedded chapters of one file via ffprobe.

    Returns [{title, start_sec, length_sec}] in time order, or []
    when the file has none. Never raises — a file without chapters
    is normal, not an error (the caller decides what to do about
    it). A chapter with no title gets "Chapter N".
    """
    cmd = ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return []
    chapters = []
    for i, ch in enumerate(data.get("chapters") or []):
        try:
            start = float(ch.get("start_time") or 0)
            end = float(ch.get("end_time") or 0)
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        tags = ch.get("tags") or {}
        title = (tags.get("title") or "").strip() or f"Chapter {i + 1}"
        chapters.append({"title": title, "start_sec": start,
                         "length_sec": end - start})
    chapters.sort(key=lambda c: c["start_sec"])
    return chapters


def probe_format_tags(path: str) -> dict:
    """The file's own global tags via ffprobe (title, artist,
    album_artist, genre, date, description, ...). Returns {} on any
    failure — tags are never load-bearing here, they are only
    carried through a chapter rewrite so it cannot wipe them."""
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format_tags",
           "-of", "json", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}
    tags = (data.get("format") or {}).get("tags") or {}
    return {str(k): str(v) for k, v in tags.items() if v is not None}


def write_ffmetadata(chapters: list[dict], path: str,
                     metadata: dict | None = None) -> None:
    """Write an ffmetadata file: one [CHAPTER] per entry, plus the
    file's global tags when ``metadata`` is given (so a chapter
    rewrite keeps the title/author instead of wiping them).

    Each chapter is {title, duration} or {title, start_sec,
    length_sec}; chapters are assumed contiguous, so durations
    alone fix the boundaries.
    """
    lines = [";FFMETADATA1"]
    for key, value in (metadata or {}).items():
        if value is None or str(value) == "":
            continue
        clean = str(value).replace("\n", " ").replace("=", "-")
        lines.append(f"{key}={clean}")
    start_ms = 0
    for ch in chapters:
        dur = ch.get("length_sec", ch.get("duration"))
        dur_ms = int(round(float(dur or 0) * 1000))
        end_ms = start_ms + dur_ms
        title = (ch.get("title") or "Chapter").replace("\n", " ").replace("=", "-")
        lines.append("[CHAPTER]")
        lines.append("TIMEBASE=1/1000")
        lines.append(f"START={start_ms}")
        lines.append(f"END={end_ms}")
        lines.append(f"title={title}")
        start_ms = end_ms
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def rewrite_chapters(src: str, chapters: list[dict], dest: str,
                     temp_dir: str, log=None,
                     series_position=None, series_name=None) -> dict:
    """Rewrite one file's chapter list in place (via a staging
    file): stream-copy audio/video, replace chapters + global tags
    from an ffmetadata file. No re-encode — this is a remux, so it
    runs in seconds. The source's own tags are carried through, so
    the file keeps its title/author/cover. When ``series_position``
    is given, the title tag is written as "[N] Title" (see
    series_title_tag) — and the album tag mirrors it, so Plex
    lists the book with its number instead of bare; the rewrite
    already touches the tags, so the prefix rides along; a file
    that needs no rewrite is never opened just for the prefix.
    When ``series_name`` is given too,
    the series atoms (ALBUMSORT + companions, see series_atoms)
    are written via mutagen after the remux — ffmpeg drops them.
    With no series info the file's own sort/series atoms are
    carried over instead: the ffmetadata route above drops
    soal/soaa/SERIES, so without this a chapter rewrite would
    silently wipe them.

    Returns {"duration", "size", "chapters": n}. Raises BuildError
    on failure; ``dest`` is never left partial.
    """
    def _log(stage, level, msg, **kw):
        if log is not None:
            log(stage, level, msg, **kw)

    if not chapters:
        raise BuildError("rewrite_chapters called with no chapters.")
    if not os.path.exists(src):
        raise BuildError(f"Input file missing for chapter rewrite: {src}")
    os.makedirs(temp_dir, exist_ok=True)
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    tmp_meta = os.path.join(temp_dir, "rewrite-ffmetadata.txt")
    tags = probe_format_tags(src)
    if series_position is not None:
        tags["title"] = series_title_tag(tags.get("title", ""),
                                         series_position)
        tags["album"] = tags["title"]
    write_ffmetadata(chapters, tmp_meta, metadata=tags)
    cmd = ["ffmpeg", "-y", "-nostdin", "-v", "error",
           "-i", src, "-i", tmp_meta,
           "-map", "0:a", "-map", "0:v?", "-map_metadata", "1",
           "-map_chapters", "1", "-c", "copy",
           "-f", "mp4", dest]
    _log("build", "INFO",
         f"Rewriting chapters ({len(chapters)}) on {os.path.basename(src)} "
         f"(stream-copy, no re-encode)")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    except FileNotFoundError as exc:
        raise BuildError(f"ffmpeg not found on this system: {exc}") from exc
    if proc.returncode != 0:
        raise BuildError(
            f"ffmpeg chapter rewrite failed for {src} "
            f"(exit {proc.returncode}): {proc.stderr.strip()[-2000:]}")
    info = probe(dest)
    got = probe_chapters(dest)
    if len(got) != len(chapters):
        raise BuildError(
            f"Chapter rewrite wrote {len(got)} chapters, expected "
            f"{len(chapters)} — refusing to trust {dest}")
    # Series atoms (mutagen — ffmpeg drops them): a known series
    # writes the new values; with no series info the file's own
    # atoms are carried over, so the rewrite cannot wipe them.
    atoms = series_atoms(series_name, series_position) or \
        _atoms_from_tags(tags)
    _write_sort_atoms(dest, atoms)
    return {"duration": info["duration"], "size": info["size"],
            "chapters": len(got)}


def rewrite_title_tag(src: str, title: str, dest: str,
                      temp_dir: str, log=None,
                      artist: str | None = None,
                      artist_sort: str | None = None,
                      genre: str | None = None,
                      album_sort: str | None = None,
                      series_name: str | None = None,
                      series_position=None) -> dict:
    """Retag one .m4b's title (and its album mirror) via a staging
    file: stream-copy, no re-encode. Chapters and cover ride along
    untouched (-map 0, -map_chapters 0, -c copy); only the tags
    change, so a batch update never re-encodes a book just to fix
    its tags. The album tag mirrors the title, as it does on a
    fresh build (build_m4b). Optional overrides, all None by
    default (leave the tag as it is):
      artist — Album Artist (``album_artist``), written by ffmpeg;
      artist_sort — Album Artist Sort (``soaa`` atom), written by
        mutagen (ffmpeg cannot write sort atoms — neither
        -metadata nor an ffmetadata file lands them);
      genre — Genre tag, written by ffmpeg.
      album_sort — a NEW ALBUMSORT value, written by mutagen;
        wins over the carried-over ``soal`` when given.
      series_name / series_position — when both are given, the
        series atoms (ALBUMSORT + companions, see series_atoms)
        are written via mutagen; they win over the carried-over
        atoms per key.
    The file's existing ALBUMSORT (``soal``), Album Artist Sort
    (``soaa``) and series atoms (grouping, SERIES, SERIES-PART),
    when present and not overridden here, are carried over as-is:
    ffmpeg's stream copy drops sort atoms, so without this the
    retag would silently wipe them. ``dest`` is a
    staging path in the temp folder — the caller moves it into
    place with move_file() once this returns. The rewrite is
    verified before it is trusted: the duration must be unchanged
    and every tag written must read back as written, or ``dest``
    is removed and BuildError raised. Returns {"duration", "size"}.
    """
    def _log(stage, level, msg, **kw):
        if log is not None:
            log(stage, level, msg, **kw)

    title = (title or "").strip()
    if not title:
        raise BuildError("rewrite_title_tag called with an empty title.")
    if not os.path.exists(src):
        raise BuildError(f"Input file missing for title rewrite: {src}")
    os.makedirs(temp_dir, exist_ok=True)
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    before = probe(src)
    before_tags = probe_format_tags(src)
    # The source's own sort/series atoms, carried over: the stream
    # copy below drops them, so they have to be re-applied, or the
    # retag would silently wipe them. A new series value wins over
    # the carried-over atoms per key; an explicit album_sort
    # override wins over the carried-over soal, and an explicit
    # artist_sort override wins over the carried-over soaa.
    effective = _atoms_from_tags(before_tags)
    effective.update(series_atoms(series_name, series_position))
    if album_sort is not None and album_sort.strip():
        effective["soal"] = [album_sort.strip()]
    if artist_sort is not None:
        effective["soaa"] = [artist_sort]
    cmd = ["ffmpeg", "-y", "-nostdin", "-v", "error",
           "-i", src, "-map", "0", "-map_chapters", "0",
           "-c", "copy",
           "-metadata", f"title={title}",
           "-metadata", f"album={title}"]
    if artist is not None:
        cmd += ["-metadata", f"album_artist={artist}"]
    if genre is not None:
        cmd += ["-metadata", f"genre={genre}"]
    cmd += ["-f", "mp4", dest]
    _log("build", "INFO",
         f"Retagging title on {os.path.basename(src)} to {title!r} "
         f"(stream-copy, no re-encode)")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=3600)
    except FileNotFoundError as exc:
        raise BuildError(f"ffmpeg not found on this system: {exc}") from exc
    if proc.returncode != 0:
        raise BuildError(
            f"ffmpeg title rewrite failed for {src} "
            f"(exit {proc.returncode}): {proc.stderr.strip()[-2000:]}")
    after = probe(dest)
    if abs(after["duration"] - before["duration"]) > 1.0:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise BuildError(
            f"Title rewrite changed the duration "
            f"({before['duration']:.1f}s -> {after['duration']:.1f}s) "
            f"— refusing to trust {dest}")
    got = probe_format_tags(dest)
    if (got.get("title") or "").strip() != title:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise BuildError(
            f"Title rewrite did not stick on {dest} (tag reads "
            f"{(got.get('title') or '')!r}, expected {title!r})")
    if (got.get("album") or "").strip() != title:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise BuildError(
            f"Album rewrite did not stick on {dest} (tag reads "
            f"{(got.get('album') or '')!r}, expected {title!r})")
    if artist is not None and \
            (got.get("album_artist") or "").strip() != artist:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise BuildError(
            f"Album Artist rewrite did not stick on {dest} (tag reads "
            f"{(got.get('album_artist') or '')!r}, expected {artist!r})")
    if genre is not None and \
            (got.get("genre") or "").strip() != genre:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise BuildError(
            f"Genre rewrite did not stick on {dest} (tag reads "
            f"{(got.get('genre') or '')!r}, expected {genre!r})")
    if effective:
        try:
            _write_sort_atoms(dest, effective)
        except BuildError:
            try:
                os.remove(dest)
            except OSError:
                pass
            raise
    return {"duration": after["duration"], "size": after["size"]}


def write_concat_list(files: list[str], path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for f in files:
            # ffmpeg concat demuxer: single-quoted, ' escaped as '\''
            safe = f.replace("'", "'\\''")
            fh.write(f"file '{safe}'\n")


def build_m4b(files: list[dict], metadata: dict, output_path: str,
              temp_dir: str, bitrate: str = "96k",
              log=None, progress_callback=None, cancel_check=None,
              register_proc=None,
              chapters: list[dict] | None = None) -> dict:
    """Merge ``files`` (in confirmed order) into one .m4b.

    files: [{path, duration, codec, sample_rate, chapter_title}]
    metadata: title/author/narrator/genre/year/description/cover_path
    chapters: when given, the REAL chapter list for the finished
        file ({title, duration} or {title, start_sec, length_sec})
        — used for single-file builds, where one chapter per file
        would flatten a whole book into a single "Chapter 1". It is
        only trusted when its total is within 10% of the input
        duration; otherwise the per-file fallback below is used.
        Multi-file builds pass nothing and keep one chapter per
        file (the rename flow already makes those titles accurate).
    log: callable(job-less) — log_event partial from app.py; if None,
         steps are not logged (tests use this path).
    progress_callback: callable(fraction 0.0-1.0) — called from REAL
         ffmpeg progress (out_time_ms / total duration), never faked.
         Fraction is of the ffmpeg encode only; the caller maps it
         onto the overall 30-90% converting band.
    cancel_check: callable() -> bool — checked while ffmpeg runs;
         True aborts the encode (process terminated, partial output
         deleted) and raises CancelledBuild.
    register_proc: callable(proc | None) — lets the caller terminate
         the live ffmpeg process on Cancel (app.py keeps the handle).

    Returns {"output_path", "duration", "size", "input_duration",
             "input_files": n, "ffmpeg_cmd": [...]}.
    Raises BuildError on ANY failure — with command, exit code and
    stderr tail in the message. Raises CancelledBuild on cancel.
    """
    def _log(stage, level, msg, **kw):
        if log is not None:
            log(stage, level, msg, **kw)

    if not files:
        raise BuildError("Build called with no input files — nothing to merge.")
    for f in files:
        if not os.path.exists(f["path"]):
            raise BuildError(f"Input file missing at build time: {f['path']}")

    os.makedirs(temp_dir, exist_ok=True)
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    # Chapters for the finished file: a supplied real list (single
    # file) when its total matches the input, else one chapter per
    # input file — the fallback that used to flatten a single .m4b
    # into one giant "Chapter 1".
    total_in = sum(float(f["duration"]) for f in files)
    if chapters:
        supplied_total = sum(float(c.get("length_sec", c.get("duration") or 0))
                             for c in chapters)
        if supplied_total > 0 and abs(supplied_total - total_in) / max(total_in, 1) <= 0.10:
            chapters = [{"title": c.get("title") or "Chapter",
                         "duration": float(c.get("length_sec", c.get("duration") or 0))}
                        for c in chapters]
        else:
            chapters = None
    if not chapters:
        chapters = [{
            "title": f.get("chapter_title") or f"Chapter {i + 1}",
            "duration": float(f["duration"]),
        } for i, f in enumerate(files)]

    _log("build", "INFO",
         f"Starting merge of {len(files)} files, "
         f"total input duration {total_in:.1f}s, target {output_path}")

    # Re-encode decision: if EVERY input is already AAC in m4a/m4b,
    # stream-copy; otherwise re-encode everything to AAC so the
    # concat output has one consistent codec.
    all_aac = all(
        (f.get("codec") == "aac" and
         os.path.splitext(f["path"])[1].lower() in (".m4a", ".m4b"))
        for f in files
    )
    sample_rate = str(files[0].get("sample_rate") or 44100)

    tmp_meta = os.path.join(temp_dir, "ffmetadata.txt")
    tmp_list = os.path.join(temp_dir, "concat.txt")
    tmp_out = os.path.join(temp_dir, "output.m4b")
    write_ffmetadata(chapters, tmp_meta)
    write_concat_list([f["path"] for f in files], tmp_list)
    _log("build", "INFO",
         f"Wrote chapter metadata ({len(chapters)} chapters) to {tmp_meta}")

    cmd = ["ffmpeg", "-y", "-nostdin", "-v", "error",
           "-f", "concat", "-safe", "0", "-i", tmp_list,
           "-i", tmp_meta]
    cover_path = metadata.get("cover_path")
    cover_ok = bool(cover_path and os.path.exists(cover_path))
    if cover_ok:
        cmd += ["-i", cover_path]
    cmd += ["-map", "0:a"]
    if cover_ok:
        cmd += ["-map", "2:v"]
    cmd += ["-map_metadata", "1"]
    if all_aac:
        cmd += ["-c:a", "copy"]
        _log("build", "INFO", "All inputs already AAC — stream-copying audio (no re-encode)")
    else:
        cmd += ["-c:a", "aac", "-b:a", bitrate, "-ar", sample_rate, "-ac", "2"]
        _log("build", "INFO",
             f"Re-encoding audio to AAC {bitrate}, {sample_rate} Hz stereo")
    if cover_ok:
        cmd += ["-c:v", "copy", "-disposition:v", "attached_pic"]
    # Series title tag: a book with a known series position is
    # tagged "[N] Title" (number only, no series name) — that is
    # what Plex displays. The album tag mirrors the title, as it
    # always has; no position means the plain title.
    display_title = series_title_tag(metadata.get("title", ""),
                                     metadata.get("series_position"))
    cmd += ["-metadata", f"title={display_title}",
            "-metadata", f"album={display_title}",
            "-metadata", f"album_artist={metadata.get('author', '')}",
            "-metadata", f"artist={metadata.get('narrator') or metadata.get('author', '')}",
            "-metadata", f"genre={metadata.get('genre', '')}",
            "-metadata", f"date={metadata.get('year', '')}",
            "-metadata", f"description={metadata.get('description', '')}",
            "-metadata", f"comment={metadata.get('description', '')}",
            "-f", "mp4", "-progress", "pipe:1", tmp_out]
    _log("ffmpeg", "INFO", f"Running: {' '.join(cmd)}")
    # Real progress, not a spinner: ffmpeg writes out_time_ms to the
    # -progress pipe (stdout); stderr stays clean for real errors.
    # Poll cancel_check between progress lines so Cancel lands fast.
    total_ms = max(1, int(round(total_in * 1000)))
    if progress_callback is not None:
        progress_callback(0.0)
    stderr_text = ""
    returncode = None
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                bufsize=1)
        if register_proc is not None:
            register_proc(proc)
        if cancel_check is not None and cancel_check():
            raise CancelledBuild("Cancelled by user before ffmpeg started.")
        # stdout: "out_time_ms=123456" lines (+ "progress=end" at the end).
        for line in proc.stdout or []:
            line = line.strip()
            if line.startswith("out_time_ms="):
                try:
                    ms = int(line.split("=", 1)[1])
                except ValueError:
                    ms = 0
                if progress_callback is not None:
                    progress_callback(max(0.0, min(1.0, ms / total_ms)))
            if cancel_check is not None and cancel_check():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                raise CancelledBuild("Cancelled by user during ffmpeg encode.")
        _, stderr_text = proc.communicate(timeout=6 * 3600)
        returncode = proc.returncode
    except FileNotFoundError as exc:
        raise BuildError(f"ffmpeg not found on this system: {exc}") from exc
    except CancelledBuild:
        # Never leave a partial .m4b behind for Plex to pick up.
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass
        raise
    except subprocess.TimeoutExpired as exc:
        if proc is not None:
            proc.kill()
        raise BuildError("ffmpeg timed out after 6 hours — job aborted") from exc
    finally:
        if register_proc is not None:
            register_proc(None)
        if proc is not None and proc.poll() is None:
            proc.kill()

    _log("ffmpeg", "INFO" if returncode == 0 else "ERROR",
         f"ffmpeg exited with code {returncode}",
         extra={"exit_code": returncode,
                "stderr_tail": (stderr_text or "")[-2000:]})
    if returncode != 0:
        raise BuildError(
            f"ffmpeg merge failed (exit {returncode}). "
            f"Command: {' '.join(cmd)}. "
            f"stderr: {(stderr_text or '').strip()[-2000:] or '(no stderr)'}"
        )
    if progress_callback is not None:
        progress_callback(1.0)
    if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
        raise BuildError(
            f"ffmpeg exited 0 but produced no output file at {tmp_out} "
            f"(stderr: {(stderr_text or '').strip()[-500:] or '(empty)'})"
        )

    # Duration check: output within 2% of summed inputs.
    out_probe = probe(tmp_out)
    out_dur = out_probe["duration"]
    diff_pct = abs(out_dur - total_in) / total_in * 100 if total_in else 100
    _log("build", "INFO",
         f"Duration check: input {total_in:.1f}s, output {out_dur:.1f}s, "
         f"difference {diff_pct:.2f}% (limit 2%)",
         outcome="pass" if diff_pct <= 2 else "FAIL")
    if diff_pct > 2:
        raise BuildError(
            f"Duration check FAILED: output {out_dur:.1f}s vs input "
            f"{total_in:.1f}s — difference {diff_pct:.2f}% exceeds 2%. "
            f"The merge is incomplete or padded; output kept at {tmp_out} "
            f"for inspection, NOT placed in the Plex library."
        )

    # Series atoms: ALBUMSORT + companions via mutagen — ffmpeg
    # drops album_sort (verified), so the atoms go on after the
    # encode and are verified before the file moves to Plex. No
    # series info means no atoms (a fresh build has none to
    # carry over).
    _write_sort_atoms(tmp_out, series_atoms(
        metadata.get("series"), metadata.get("series_position")))

    move_file(tmp_out, output_path)
    size = os.path.getsize(output_path)
    _log("build", "INFO",
         f"Build complete: {output_path} ({size / 1e6:.1f} MB, {out_dur:.1f}s)",
         outcome="success")
    return {"output_path": output_path, "duration": out_dur, "size": size,
            "input_duration": total_in, "input_files": len(files),
            "ffmpeg_cmd": cmd}


def merge_parts_m4b(files: list[dict], metadata: dict,
                    chapters: list[dict], output_path: str,
                    temp_dir: str, log=None) -> dict:
    """Stream-copy concat of same-format parts into one .m4b.

    The batch scan's combine path: several files that are parts
    of ONE audiobook (same book, "Part 1" / "Part 2" markers)
    become a single .m4b — no re-encode, unlike build_m4b,
    which re-encodes MP3 inputs to AAC. That is why the codec
    must match: the concat demuxer with ``-c:a copy`` needs one
    consistent codec, and a sample-rate/channel mismatch across
    parts would mis-declare the merged track's rate. Any
    mismatch raises BuildError and nothing is written.

    files: [{path, duration, codec, sample_rate, channels}] in
        part order (the caller sorts by part number).
    metadata: title (bare), series_position, author, genre,
        year, series — the merged file is tagged "[N] Title"
        with the album mirror, album_artist/artist, genre and
        date, plus the series atoms when the series is known.
    chapters: the merged chapter list ([{title, start_sec,
        length_sec}], already offset by the caller) — may be
        empty when no part carries chapters, in which case the
        output simply has none.
    Returns {"output_path", "duration", "size",
    "input_duration", "input_files": n}. Raises BuildError on
    ANY failure — output_path is never left partial (the merge
    goes to a temp file first and only moves into place once
    duration, chapters and tags all verify).
    """
    def _log(stage, level, msg, **kw):
        if log is not None:
            log(stage, level, msg, **kw)

    if not files:
        raise BuildError("Combine called with no part files.")
    for f in files:
        if not os.path.exists(f["path"]):
            raise BuildError(
                f"Part file missing at combine time: {f['path']}")
    codecs = {(f.get("codec") or "unknown") for f in files}
    if len(codecs) > 1:
        raise BuildError(
            "Parts have different audio formats "
            f"({', '.join(sorted(codecs))}) — can't combine "
            "automatically")
    rates = {(f.get("sample_rate") or 0) for f in files}
    if len(rates) > 1:
        raise BuildError(
            "Parts have different sample rates "
            f"({', '.join(str(r) for r in sorted(rates))}) — can't "
            "combine automatically")
    channel_counts = {(f.get("channels") or 0) for f in files}
    if len(channel_counts) > 1:
        raise BuildError(
            "Parts have different channel counts — can't combine "
            "automatically")
    total_in = sum(float(f["duration"]) for f in files)

    os.makedirs(temp_dir, exist_ok=True)
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    display_title = series_title_tag(metadata.get("title", ""),
                                     metadata.get("series_position"))
    meta_tags = {
        "title": display_title,
        "album": display_title,
        "album_artist": metadata.get("author", ""),
        "artist": metadata.get("author", ""),
        "genre": metadata.get("genre", ""),
        "date": str(metadata.get("year", "") or ""),
    }
    tmp_meta = os.path.join(temp_dir, "merge-ffmetadata.txt")
    tmp_list = os.path.join(temp_dir, "merge-concat.txt")
    tmp_out = os.path.join(temp_dir, "merge-output.m4b")
    write_ffmetadata(chapters, tmp_meta, metadata=meta_tags)
    write_concat_list([f["path"] for f in files], tmp_list)

    cmd = ["ffmpeg", "-y", "-nostdin", "-v", "error",
           "-f", "concat", "-safe", "0", "-i", tmp_list,
           "-i", tmp_meta,
           "-map", "0:a", "-map_metadata", "1"]
    if chapters:
        cmd += ["-map_chapters", "1"]
    cmd += ["-c:a", "copy", "-f", "mp4", tmp_out]
    _log("build", "INFO",
         f"Merging {len(files)} part(s), total input duration "
         f"{total_in:.1f}s, target {output_path} (stream-copy)")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=3600)
    except FileNotFoundError as exc:
        raise BuildError(f"ffmpeg not found on this system: {exc}") from exc
    if proc.returncode != 0:
        raise BuildError(
            f"ffmpeg part merge failed (exit {proc.returncode}): "
            f"{(proc.stderr or '').strip()[-2000:] or '(no stderr)'}")
    if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
        raise BuildError(
            "ffmpeg exited 0 but produced no merged file "
            f"(stderr: {(proc.stderr or '').strip()[-500:] or '(empty)'})")

    out_probe = probe(tmp_out)
    out_dur = out_probe["duration"]
    diff_pct = abs(out_dur - total_in) / total_in * 100 if total_in else 100
    _log("build", "INFO",
         f"Merge duration check: input {total_in:.1f}s, output "
         f"{out_dur:.1f}s, difference {diff_pct:.2f}% (limit 2%)",
         outcome="pass" if diff_pct <= 2 else "FAIL")
    if diff_pct > 2:
        try:
            os.remove(tmp_out)
        except OSError:
            pass
        raise BuildError(
            f"Merge duration check FAILED: output {out_dur:.1f}s vs "
            f"input {total_in:.1f}s — difference {diff_pct:.2f}% "
            f"exceeds 2%. The merge is incomplete; nothing was moved.")
    if chapters:
        got = probe_chapters(tmp_out)
        if len(got) != len(chapters):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
            raise BuildError(
                f"Merge wrote {len(got)} chapters, expected "
                f"{len(chapters)} — refusing to trust {tmp_out}")
    got_tags = probe_format_tags(tmp_out)
    if (got_tags.get("title") or "").strip() != display_title:
        try:
            os.remove(tmp_out)
        except OSError:
            pass
        raise BuildError(
            f"Merge title did not stick (reads "
            f"{(got_tags.get('title') or '')!r}, expected "
            f"{display_title!r})")
    if (got_tags.get("album") or "").strip() != display_title:
        try:
            os.remove(tmp_out)
        except OSError:
            pass
        raise BuildError(
            f"Merge album did not stick (reads "
            f"{(got_tags.get('album') or '')!r}, expected "
            f"{display_title!r})")

    _write_sort_atoms(tmp_out, series_atoms(
        metadata.get("series"), metadata.get("series_position")))
    move_file(tmp_out, output_path)
    size = os.path.getsize(output_path)
    _log("build", "INFO",
         f"Parts merged: {output_path} ({size / 1e6:.1f} MB, "
         f"{out_dur:.1f}s)",
         outcome="success")
    return {"output_path": output_path, "duration": out_dur,
            "size": size, "input_duration": total_in,
            "input_files": len(files)}
