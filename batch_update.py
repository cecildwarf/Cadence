"""
Cadence — batch update for books already in Plex.

One-button scan: a single tap scans the completed (Plex output)
folder and applies best practices across the library.

  * Small fixes apply AUTOMATICALLY, no approval needed:
      - the "[N] Title" series prefix on the title tag (see
        build.series_title_tag),
      - the ALBUMSORT value "{series} - {NN}" (zero-padded, see
        build.series_sort_value) plus the companion series atoms
        (grouping, SERIES, SERIES-PART — see build.series_atoms),
        written by the retag alongside the title prefix,
      - folder-structure corrections (author / series / book,
        via plex_output),
      - author canonicalisation: Album Artist "First Last"
        everywhere, Album Artist Sort "Last, First" everywhere
        (a file whose Album Artist reads "Sage, Angie" is
        corrected to "Angie Sage" with sort "Sage, Angie"),
      - Genre: the named categories, ";"-separated, merged
        (union, deduped) with the genres already on the file.
        Genre is categories ONLY — a series name never goes in
        Genre. Series live in Plex collections instead, which no
        file tag can create: collections are built by hand in
        Plex for now, so the scan also outputs a per-series list
        (series name, then its books in reading order) to work
        down from. No collection work is done by this tab.
  * Anything flagged as a problem is shown with the reason why,
    plus an approve / don't approve choice per problem — it only
    applies if he approves it. These ALWAYS need approval:
      1. a folder whose books cannot be told apart — files that
         might be separate audiobooks or parts of one audiobook,
         with too little information to decide (see
         classify_folder_group); and
      2. anything majorly destructive — here, that is a move
         whose destination already exists (approving overwrites
         the file already there).
  * A folder holding several CLEARLY separate audiobooks needs
    no approval: each book's small fixes apply on their own.
    Files that are clearly parts of ONE audiobook are combined
    into a single .m4b automatically (chapters merged, parts
    moved to Processed only after the merge verifies) — see
    combine_parts.
  * Unreadable files are flagged too (no approve — there is
    nothing to apply), as is a move into a folder that already
    holds another audiobook.
  * Tag and folder fixes only — no re-encoding. A tag fix is a
    stream-copy retag (build.rewrite_title_tag); a folder fix
    is build.move_file(), the cross-device-safe move. A move
    never deletes folders: an old folder left empty stays in
    place. Two exceptions, both stream-copy, never re-encoded:
    a converting source (.mp3 or .opus) is written out as .m4b
    when it is fixed (the retag writes .m4b), and parts of one
    book are concatenated into a single .m4b
    (build.merge_parts_m4b).
  * The scan covers .m4b, .mp3 AND .opus files in the completed
    folder — an .mp3 or .opus is an audiobook too, fixed exactly
    like an .m4b.
  * Authors appearing in two forms across the library ("Angie
    Sage" on some files, "Sage, Angie" on others) are flagged in
    the results. The files are fixed automatically, but fixing
    the files alone does NOT merge entries already split in Plex
    — that takes a manual Merge in Plex Web (or a Plex Dance)
    once, after which refresh stays clean.

Series resolution, per book, in order:
  1. The title tag's own "[N] " prefix — the file's own metadata
     is the authority for its position when it carries one.
  2. A "[Series N]" hint in the book folder or filename
     ("2013 - Septimus Heap, Book Seven Fyre [Septimus Heap 7]")
     — the hint is the authority for the series NAME.
  3. An audnexus lookup by title+author (the caller supplies
     lookup_fn; a failed lookup just means no series from that
     source — the scan moves on). The lookup also fills a missing
     series name or year.
  No series found anywhere -> the title tag is left alone.
  A series position with no series name is also left alone on
  the folder side: a series book must not be moved out of its
  series folder just because the name could not be resolved.

Pure-ish functions (no Flask, no globals) so they are easy to
unit-test; app.py only wires the endpoints around them.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections import Counter

import build as build_mod
import plex_output

AUTHOR_SPLIT_NOTE = (
    "Fixing the files alone will not merge split entries already "
    "in Plex — merge them once in Plex Web (or a Plex Dance), "
    "then refresh stays clean.")

_SERIES_HINT_RE = re.compile(r"\[([^\]]+?)\s+(\d+(?:\.\d+)?)\s*\]")
_TITLE_PREFIX_RE = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\s*\]\s*(.+)$",
                              re.DOTALL)


def _normalise_position(value) -> str | None:
    """'7' / '7.0' -> '7', '1.5' -> '1.5', junk/negative -> None.
    Same normalisation as build's series positions, so a folder
    hint and a lookup agree on the text."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")) or num < 0:
        return None
    return str(int(num)) if num.is_integer() else str(num)


def strip_title_prefix(title: str) -> tuple[str, str | None]:
    """('[7] Fyre') -> ('Fyre', '7'); ('Fyre') -> ('Fyre', None)."""
    if not title:
        return "", None
    match = _TITLE_PREFIX_RE.match(title.strip())
    if not match:
        return title.strip(), None
    return match.group(2).strip(), _normalise_position(match.group(1))


def parse_series_hint(text: str) -> tuple[str | None, str | None]:
    """('[Septimus Heap 7]' in a folder or file name) ->
    ('Septimus Heap', '7'). Anything else -> (None, None)."""
    if not text:
        return None, None
    match = _SERIES_HINT_RE.search(text)
    if not match:
        return None, None
    name = match.group(1).strip()
    position = _normalise_position(match.group(2))
    if not name or position is None:
        return None, None
    return name, position


def canonical_author(artist: str) -> str | None:
    """The canonical "First Last" form of an Album Artist tag.

    "Sage, Angie" -> "Angie Sage" (exactly one comma: "Last,
    First" flipped). "Angie Sage" is already canonical. Returns
    None when the name cannot be canonicalised safely — two or
    more commas ("Sage, Angie, Jr.") — so the caller leaves the
    tag alone instead of guessing."""
    text = " ".join((artist or "").split())
    if not text:
        return None
    if text.count(",") >= 2:
        return None
    if text.count(",") == 1:
        last, first = text.split(",", 1)
        return " ".join((first.strip() + " " + last.strip()).split())
    return text


def author_sort_name(canonical: str) -> str | None:
    """The "Last, First" sort form of a canonical "First Last"
    name: the last whitespace-separated token moves to the front.
    "Angie Sage" -> "Sage, Angie". A single-word name sorts as
    itself ("Madonna" -> "Madonna"). None when there is no name
    to sort."""
    if not canonical:
        return None
    tokens = canonical.split()
    if not tokens:
        return None
    if len(tokens) == 1:
        return tokens[0]
    return f"{tokens[-1]}, {' '.join(tokens[:-1])}"


def author_key(artist: str) -> str:
    """Order-insensitive key for grouping one author's spellings:
    the name's alphanumeric tokens, lowercased and sorted.
    "Angie Sage" and "Sage, Angie" share a key; "Angie Sage"
    and "Ann Author" do not."""
    tokens = re.findall(r"[a-z0-9]+", (artist or "").lower())
    return " ".join(sorted(tokens))


def parse_categories(value) -> list[str]:
    """'Fantasy; LitRPG, Cozy' -> ['Fantasy', 'LitRPG', 'Cozy'].
    Splits on ';' or ','; trims; dedups case-insensitively,
    keeping the first casing. Accepts a string or a list."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw = [str(v) for v in value]
    else:
        raw = re.split(r"[;,]", str(value))
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        item = " ".join(item.split())
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def parse_genres(tag: str) -> list[str]:
    """The genres already on a file: its Genre tag, split on ';'
    (Plex's separator). Commas inside a genre are left alone —
    only ';' is ever treated as a separator here."""
    if not tag:
        return []
    return [g.strip() for g in str(tag).split(";") if g.strip()]


def compose_genres(categories: list[str],
                   existing: list[str]) -> str:
    """The Genre tag for a book: the named categories, then
    the file's own genres — union, deduped case-insensitively,
    '; '-joined (Plex splits ';' into separate browsable genres).
    Genre is categories ONLY: a series name never goes in Genre
    (series live in Plex collections, which no file tag creates).
    Nothing to write (no categories, no existing genres) -> "".
    """
    ordered: list[str] = []
    seen: set[str] = set()
    for item in list(categories) + list(existing):
        item = " ".join(str(item).split())
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(item)
    return "; ".join(ordered)


def _most_common(values: list[str]) -> str:
    """The most frequent value (ties: first seen)."""
    return Counter(values).most_common(1)[0][0]


def _position_sort_key(position: str) -> tuple[float, str]:
    """Reading-order key: numeric positions first (1 before 2
    before 10), a book with no known position last."""
    try:
        return (float(position), "")
    except (TypeError, ValueError):
        return (float("inf"), "")


def group_series(books: list[dict]) -> list[dict]:
    """Per-series list for building Plex collections by hand:
    every scanned book with a recognised series, grouped by
    series name (case-insensitive — "Septimus Heap" and
    "septimus heap" are one series) and ordered by series
    position within the group; a book with no known position
    comes last. Returns [{"series", "books": [{"title", "author",
    "position", "rel_path"}]}] sorted by series name. Books with
    no series are not listed."""
    groups: dict[str, dict] = {}
    for book in books:
        name = (book.get("series") or "").strip()
        if not name:
            continue
        key = name.lower()
        group = groups.setdefault(key, {"names": [], "books": []})
        group["names"].append(name)
        group["books"].append({
            "title": book.get("title") or "",
            "author": book.get("author") or "",
            "position": book.get("series_position") or "",
            "rel_path": book.get("rel_path") or "",
        })
    out: list[dict] = []
    for key in sorted(groups):
        group = groups[key]
        books_sorted = sorted(
            group["books"],
            key=lambda b: (_position_sort_key(b["position"]),
                           b["title"].lower(), b["author"].lower()))
        out.append({"series": _most_common(group["names"]),
                    "books": books_sorted})
    return out


def _tags(path: str) -> dict:
    """The file's own tags via ffprobe: title, author
    (album_artist, else artist), year (date, first 4 chars),
    the raw Album Artist tag, the Album Artist Sort tag
    (``sort_album_artist``, ffprobe's name for the ``soaa``
    atom — verified to round-trip via mutagen; ffmpeg's stream
    copy drops it), the ALBUMSORT tag (``sort_album``, ffprobe's
    name for the ``soal`` atom — same mutagen story), the Album
    tag (``album`` — Plex lists audiobooks as albums, so a bare
    album shows up bare in Plex even when the track title
    carries the [N] prefix) and the Genre tag. Missing tags are
    empty strings — never an exception."""
    raw = build_mod.probe_format_tags(path)
    # Ogg/Opus files carry their tags on the stream (Vorbis
    # comments), not the format — format tags come back empty
    # for them, so fill the gaps from the stream tags. Format
    # tags win on a key collision.
    merged = dict(build_mod.probe_stream_tags(path))
    merged.update(raw)
    raw = merged
    lower = {str(k).lower(): str(v) for k, v in raw.items()}

    def get(*names: str) -> str:
        for name in names:
            value = (lower.get(name) or "").strip()
            if value:
                return value
        return ""

    return {
        "title": get("title"),
        "author": get("album_artist", "albumartist", "artist"),
        "year": (get("date") or "")[:4],
        "album_artist": get("album_artist", "albumartist"),
        "artist_sort": get("sort_album_artist", "album_artist_sort",
                           "sort_albumartist", "artist_sort"),
        "album_sort": get("sort_album", "album_sort"),
        "album": get("album"),
        "genre": get("genre"),
    }


def _is_inside(base: str, path: str) -> bool:
    """True when path resolves inside base (path-traversal guard)."""
    if not base or not path:
        return False
    base_real = os.path.realpath(base)
    target = os.path.realpath(path)
    return os.path.commonpath([base_real, target]) == base_real


def _count_audiobooks(folder: str, exclude=None) -> int:
    """Audiobooks (.m4b, .mp3 and .opus, not dot-files) sitting
    in one folder. ``exclude`` (one path, or several) is left
    out of the count — the destination-occupied gate counts the
    OTHER books in a folder, not the book being moved (or the
    parts being combined out of it). The plain count (no
    exclude) includes the book itself: the folder reason says
    "N other audiobooks", i.e. count minus one."""
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    if exclude is None:
        excluded: set[str] = set()
    elif isinstance(exclude, (str, os.PathLike)):
        excluded = {os.path.realpath(exclude)}
    else:
        excluded = {os.path.realpath(p) for p in exclude}
    count = 0
    for n in names:
        if n.startswith("."):
            continue
        if os.path.splitext(n)[1].lower() not in (
                ".m4b", ".mp3", ".opus"):
            continue
        if os.path.realpath(os.path.join(folder, n)) in excluded:
            continue
        count += 1
    return count


def _folder_reason(live_count: int) -> str:
    """Safety-flag wording for the multi-file gate: how many
    OTHER audiobooks share this book's folder. The flag is
    about this book needing a yes before it moves out, not a
    plan to do anything to the folder. A folder down to one
    book says so plainly."""
    if live_count <= 1:
        return ("Folder holds 1 audiobook — the others have "
                "moved out since the scan")
    others = live_count - 1
    return (f"Shares a folder with {others} other "
            f"audiobook{'s' if others != 1 else ''} — "
            f"moving this book needs your yes")


def _refresh_folder_segment(reason: str, live_count: int) -> str:
    """Replace the multi-file segment of a joined reason
    (" · "-separated) with the live count; the other segments
    (Already in Plex, ...) are kept exactly as scanned."""
    parts = reason.split(" · ")
    for i, part in enumerate(parts):
        if "multi_file_folder" in problem_reason_kinds(part):
            parts[i] = _folder_reason(live_count)
            break
    return " · ".join(parts)


def refresh_problem_folder_counts(problems: list[dict]) -> None:
    """Recount the audiobooks (.m4b + .mp3 + .opus) in each
    actionable problem's folder RIGHT NOW and rewrite the
    multi-file count in its served reason (cached by folder —
    many problems share one). The persisted scan record is
    never touched: callers refresh the copy served from the
    status endpoint, so the scan-time truth stays on disk and
    the card shows today's count. A folder that no longer holds
    the file (or any audiobook) keeps its scan-time reason —
    approve re-validates the file anyway. An ambiguity
    explanation ("Can't tell if...") is a separate " · "
    segment and is kept exactly as scanned — only the count
    segment is rewritten."""
    cache: dict[str, int] = {}
    for problem in problems or []:
        if not problem.get("can_approve"):
            continue
        reason = (problem.get("reason")
                  or problem.get("flag_reason") or "")
        if "multi_file_folder" not in problem_reason_kinds(reason):
            continue
        folder = os.path.dirname(problem.get("path") or "")
        if not folder:
            continue
        if folder not in cache:
            cache[folder] = _count_audiobooks(folder)
        live = cache[folder]
        if live < 1:
            continue
        refreshed = _refresh_folder_segment(reason, live)
        problem["reason"] = refreshed
        problem["flag_reason"] = refreshed
        problem["folder_file_count"] = live


def resolve_series(path: str, output_dir: str, tags: dict,
                   duration: float, lookup_fn=None) -> dict:
    """(series name, position, source, year, author) for one book.

    lookup_fn(title, author, duration) -> normalised metadata
    record (or None) — the caller supplies it; None means no
    lookup is attempted. A failed lookup is swallowed: it only
    ever fills gaps, never blocks the scan.
    """
    rel = os.path.relpath(path, output_dir)
    parts = rel.split(os.sep)
    hint_name, hint_position = None, None
    # Innermost folder first — the book folder usually carries the
    # hint — then the filename.
    for part in reversed(parts[:-1]):
        hint_name, hint_position = parse_series_hint(part)
        if hint_name and hint_position:
            break
    if not (hint_name and hint_position):
        fname, fpos = parse_series_hint(
            os.path.splitext(parts[-1])[0])
        if fname and fpos:
            hint_name, hint_position = fname, fpos

    bare, embedded_position = strip_title_prefix(tags.get("title", ""))
    # The file's own tag is the authority for its position when it
    # carries one; the folder hint is the authority for the name.
    position = embedded_position or hint_position
    name = hint_name
    source = "embedded" if embedded_position else (
        "hint" if hint_position else "none")
    year = tags.get("year", "")
    author = tags.get("author", "")

    if lookup_fn is not None and (position is None or not name):
        record = None
        try:
            record = lookup_fn(bare, author, duration)
        except Exception:
            record = None
        if record:
            if position is None:
                position = _normalise_position(
                    record.get("series_position"))
            if not name:
                name = (record.get("series") or "").strip() or None
            if not year:
                year = (str(record.get("year") or "").strip())[:4]
            if not author:
                author = (record.get("author") or "").strip()
            if position is not None or name:
                source = "lookup"
    return {"name": name or "", "position": position or "",
            "source": source if (position or name) else "none",
            "year": year, "author": author, "bare_title": bare}


_DAMAGED_PLAIN = (
    "This file is damaged and can't be read. Re-download it "
    "from its source — retagging can't fix it.")
_UNREADABLE_PLAIN = (
    "Cadence couldn't read this file. Re-download it from its "
    "source and scan again.")
_UNOPENABLE_PLAIN = (
    "Cadence couldn't open this file. Check it's still there "
    "and readable, then scan again.")


def plain_unreadable_reason(exc: Exception) -> tuple[str, str]:
    """(plain reason, raw exception text) for a file Cadence
    could not read. The card shows the plain reason only — the
    raw ffprobe dump never belongs on a main page (full errors
    live in Logs). The raw text rides along as the technical
    detail, behind a toggle on the card.

    A missing moov atom (or "Invalid data found when processing
    input") means the file's index is gone — usually a download
    cut off partway — and no retag or repair inside Cadence can
    bring it back: the file has to be re-downloaded."""
    raw = str(exc)
    if isinstance(exc, OSError):
        return _UNOPENABLE_PLAIN, raw
    if "moov atom not found" in raw or \
            "Invalid data found when processing input" in raw:
        return _DAMAGED_PLAIN, raw
    return _UNREADABLE_PLAIN, raw


def split_legacy_unreadable_reason(problem: dict) -> None:
    """Split a saved failed problem's raw probe dump into a plain
    reason + technical detail, in place, on the SERVED copy
    only — the persisted record is never rewritten. States saved
    before the plain wording existed carry the dump as the
    reason ("Unreadable: ffprobe failed for ..."); after this
    split the card reads plainly without waiting for a re-scan.
    Rows that already carry a technical detail, or whose reason
    is not a probe dump, are left alone."""
    if not problem.get("failed") or problem.get("technical_detail"):
        return
    reason = problem.get("reason") or ""
    if "ffprobe" not in reason:
        return
    plain, _raw = plain_unreadable_reason(
        Exception(reason.replace("Unreadable: ", "", 1)))
    problem["reason"] = plain
    problem["technical_detail"] = reason


def _try_salvage(path: str, exc: Exception,
                 temp_dir: str | None,
                 processed_dir: str | None) -> dict | None:
    """One salvage attempt for a probe failure, else None. Only
    for .m4b files whose error says the moov is missing (or the
    input data is invalid) — other probe failures (timeout,
    unparseable output, zero duration) have no atom-size repair
    to attempt. A salvage also needs a temp folder for the
    repaired copy and a Processed folder for the original to go
    to afterwards; without either, there is nowhere safe for
    the repair to land, so no attempt is made. Never raises."""
    if not temp_dir or not (processed_dir or "").strip():
        return None
    if os.path.splitext(path)[1].lower() != ".m4b":
        return None
    text = str(exc)
    if "moov atom not found" not in text and \
            "Invalid data found when processing input" not in text:
        return None
    try:
        return build_mod.salvage_moov(path, temp_dir)
    except Exception:
        return None


def scan_book(path: str, output_dir: str, lookup_fn=None,
              folder_audiobook_count: int = 1,
              categories: list[str] | None = None,
              temp_dir: str | None = None,
              processed_dir: str | None = None) -> dict:
    """The batch-update proposal for one audiobook (.m4b, .mp3
    or .opus).

    Returns {"path", "rel_path", "filename", "author", "title",
    "current_title", "new_title" | None, "current_folder",
    "new_folder" | None, "destination" | None, "series",
    "series_position", "series_source", "year",
    "has_title_tag", "changes": [...],
    "raw_author", "current_artist_sort", "new_artist" | None,
    "new_artist_sort" | None, "current_album_sort",
    "new_album_sort" | None, "current_album", "new_album" | None,
    "current_genre", "new_genre" |
    None, "folder_file_count", "flag_reason", "needs_approval"}.
    "changes" is empty when the book is already fine; "flag_reason"
    is "" for a small fix that may auto-apply, and the reason it
    needs approval otherwise. An unreadable file returns
    {"path", "skipped": plain reason, "skipped_detail": raw
    ffprobe text} instead — the card shows the plain reason,
    the raw text rides behind a toggle. A file whose probe
    fails with a missing moov gets ONE salvage attempt first
    (see _try_salvage): when the moov is present behind a
    corrupt atom size, the repaired copy is scanned as the
    book, and the proposal carries "salvaged" so apply_row
    can place the repair and archive the original. Nothing is
    written, moved or retagged here. "has_title_tag" says
    whether the file carries its own title tag (a file looked
    up under its filename has none — folder classification
    needs to know).

    A converting source (.mp3 or .opus) fixed here becomes .m4b:
    the retag writes .m4b staging, so whenever such a file has
    changes its destination filename ends in .m4b (a .m4b stream
    landing in a .mp3/.opus-named file would be broken). A
    move-only converting file is retagged on the way (same tags,
    new container) — see apply_row.

    Author: a file whose Album Artist is in "Last, First" form
    (contains a comma) or whose Album Artist Sort does not match
    the sort form derived from the canonical name is a small
    fix — both tags are corrected automatically. The canonical
    author also drives the folder check, so a "Sage, Angie"
    file is not proposed into a "Sage, Angie" folder and then
    retagged "Angie Sage" — it goes straight to the "Angie
    Sage" folder. A missing Album Artist tag is left alone (the
    file has no artist to canonicalise); a name with two or more
    commas is left alone too (it cannot be flipped safely).

    Genre: when ``categories`` are given, the file's Genre tag is
    set to the categories merged with its existing genres
    (union, deduped, ";"-separated) — a small fix. Genre is
    categories ONLY; a series name is never written into it.
    With no categories, the Genre tag is never touched.
    """
    salvaged = None
    try:
        info = build_mod.probe(path)
    except Exception as exc:
        salvaged = _try_salvage(path, exc, temp_dir, processed_dir)
        if salvaged is None:
            plain, raw = plain_unreadable_reason(exc)
            return {"path": path, "skipped": plain,
                    "skipped_detail": f"Unreadable: {raw}"}
        try:
            info = build_mod.probe(salvaged["temp_path"])
        except Exception:
            plain, raw = plain_unreadable_reason(exc)
            return {"path": path, "skipped": plain,
                    "skipped_detail": f"Unreadable: {raw}"}
    # Tags come from the repaired copy when salvaged (the
    # original cannot be read); every path/folder decision
    # below still uses the original's location.
    read_path = salvaged["temp_path"] if salvaged else path
    tags = _tags(read_path)
    filename = os.path.basename(path)
    stem = os.path.splitext(filename)[0]
    has_title_tag = bool(tags["title"])
    title_tag = tags["title"] or stem
    # Series resolution works on the effective title — a file with
    # no title tag is looked up under its filename.
    tags = {**tags, "title": title_tag}
    series = resolve_series(path, output_dir, tags,
                            info["duration"], lookup_fn)
    bare = series["bare_title"]
    author = series["author"]
    position = series["position"] or None
    name = series["name"]

    changes: list[str] = []
    new_title = None
    new_album = None
    current_album = tags["album"]
    if position is not None:
        expected = build_mod.series_title_tag(bare, position)
        if expected != title_tag:
            new_title = expected
            changes.append("title")
        # ALBUM: Plex lists audiobooks as albums, and the album
        # name comes from the ALBUM tag — a bare album shows up
        # bare in Plex even when the track title carries the [N]
        # prefix. The album mirrors the expected (prefixed)
        # title, same as on a fresh build. A book with no series
        # position gets no album fix, same as no title fix.
        if (current_album or "").strip() != expected:
            new_album = expected
            changes.append("album")

    # ALBUMSORT: a series book's sort value is "{series} - {NN}"
    # (position zero-padded, see build.series_sort_value) — a
    # small fix, written by the retag alongside the title prefix
    # (the companion series atoms ride along with it). A book
    # that already carries the right value needs nothing; a book
    # with no series (no name or no position) gets no sort value.
    current_album_sort = tags["album_sort"]
    new_album_sort = None
    expected_sort = build_mod.series_sort_value(name, position)
    if expected_sort is not None and \
            (current_album_sort or "").strip() != expected_sort:
        new_album_sort = expected_sort
        changes.append("albumsort")

    # Author canonicalisation. The folder check below uses the
    # canonical author, so the folder and the tag agree after
    # the fix.
    raw_artist = tags["album_artist"]
    current_artist_sort = tags["artist_sort"]
    new_artist = None
    new_artist_sort = None
    folder_author = author
    if raw_artist:
        canonical = canonical_author(raw_artist)
        if canonical is not None:
            folder_author = canonical
            expected_sort = author_sort_name(canonical)
            if canonical != raw_artist:
                new_artist = canonical
            if expected_sort is not None:
                current_sort = (current_artist_sort or "").strip()
                if not current_sort or \
                        current_sort.lower() != expected_sort.lower():
                    new_artist_sort = expected_sort
            if new_artist is not None or new_artist_sort is not None:
                changes.append("author")

    # Genre: categories merged with the file's own genres.
    existing_genres = parse_genres(tags["genre"])
    new_genre = None
    if categories:
        expected_genre = compose_genres(categories, existing_genres)
        if {g.lower() for g in parse_genres(expected_genre)} != \
                {g.lower() for g in existing_genres}:
            new_genre = expected_genre
            changes.append("genre")

    new_folder = None
    destination = None
    # A converting source (.mp3 or .opus) fixed here becomes
    # .m4b (the retag writes .m4b staging), so its destination
    # filename ends in .m4b whenever the file will be retagged
    # or moved.
    needs_convert = os.path.splitext(filename)[1].lower() in (
        ".mp3", ".opus")
    dest_filename = (stem + ".m4b") if needs_convert else filename
    # Folder check needs a real author and title, and — when the
    # book is in a series — a series name: without it the right
    # folder cannot be computed, so the folder is left alone
    # rather than the book being moved out of its series folder.
    if folder_author and bare and (position is None or name):
        meta = {"author": folder_author, "title": bare, "series": name,
                "series_position": position or "",
                "year": series["year"]}
        expected_folder = os.path.dirname(
            plex_output.plex_output_path(output_dir, meta))
        actual_folder = os.path.dirname(path)
        if (os.path.realpath(expected_folder)
                != os.path.realpath(actual_folder)):
            new_folder = expected_folder
            destination = os.path.join(expected_folder, dest_filename)
            changes.append("move")
    # A retag-only converting file still converts: its
    # destination is the .m4b name in the same folder, so the
    # retag lands in a file Plex (and the next scan) reads as
    # .m4b.
    if needs_convert and destination is None and (
            new_title is not None or new_album is not None
            or new_artist is not None or new_artist_sort is not None
            or new_genre is not None or new_album_sort is not None):
        destination = os.path.join(os.path.dirname(path), dest_filename)

    # Approval gates. The multi-file reason below is the
    # count-based default — scan_output_dir re-decides it per
    # folder after classifying the folder (see
    # classify_folder_group): separate books have the reason
    # stripped, ambiguous groups get the ambiguity explanation
    # appended, and parts groups lose their per-file proposals
    # to the combine. A move onto an existing file would
    # overwrite it, and a move into a folder that already holds
    # another audiobook would leave two books in one folder —
    # both wait for approval too. The destination-occupied
    # count leaves the book itself out: a retag-only converting
    # file converts in its own folder, and that folder already
    # holding this one book is not a second book.
    reasons: list[str] = []
    if changes and folder_audiobook_count > 1:
        reasons.append(_folder_reason(folder_audiobook_count))
    if destination is not None and os.path.exists(destination):
        reasons.append("Already in Plex")
    elif destination is not None and _count_audiobooks(
            os.path.dirname(destination), exclude=path) > 0:
        reasons.append("Destination folder already holds an audiobook")

    return {
        "path": path,
        "rel_path": os.path.relpath(path, output_dir),
        "filename": filename,
        "author": folder_author,
        "title": bare,
        "current_title": title_tag,
        "new_title": new_title,
        "current_folder": os.path.relpath(
            os.path.dirname(path), output_dir),
        "new_folder": (os.path.relpath(new_folder, output_dir)
                       if new_folder else None),
        "destination": destination,
        "series": name,
        "series_position": position or "",
        "series_source": series["source"],
        "year": series["year"],
        "has_title_tag": has_title_tag,
        "changes": changes,
        "raw_author": raw_artist,
        "current_artist_sort": current_artist_sort,
        "new_artist": new_artist,
        "new_artist_sort": new_artist_sort,
        "current_album_sort": current_album_sort,
        "new_album_sort": new_album_sort,
        "current_album": current_album,
        "new_album": new_album,
        "current_genre": tags["genre"],
        "new_genre": new_genre,
        "folder_file_count": folder_audiobook_count,
        "flag_reason": " · ".join(reasons),
        "needs_approval": bool(reasons),
        "salvaged": salvaged,
    }


_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20,
}
_PART_RE = re.compile(
    r"\b(?:part|pt\.?|disc|disk|cd)[\s._-]*(\d+|"
    + "|".join(_WORD_NUMBERS)
    + r")\b(?:\s+of\s+\d+)?",
    re.IGNORECASE)
_PART_OF_RE = re.compile(r"\b(\d+)\s+of\s+(\d+)\b", re.IGNORECASE)
_AMBIG_PREFIX = ("Can't tell if these are separate books or parts "
                 "of one book")


def _part_number(text: str) -> int | None:
    """The part number a filename or title tag carries ("Part 2",
    "Pt. 1", "Disc 3", "CD 1", "1 of 2", "Part One") — else
    None. "Book N" and "Vol. N" are series positions, never
    part markers, so they are not matched here."""
    if not text:
        return None
    match = _PART_RE.search(text)
    if match:
        raw = match.group(1).lower()
        if raw.isdigit():
            return int(raw)
        return _WORD_NUMBERS.get(raw)
    match = _PART_OF_RE.search(text)
    if match:
        return int(match.group(1))
    return None


def _strip_part_marker(text: str) -> str:
    """Remove a part marker ("Part 1", "1 of 2", ...) from a
    title or filename stem, tidying what it leaves behind —
    "Dune - Part 1" -> "Dune", "Dune (Part 1)" -> "Dune".
    Text with no marker comes back unchanged (only stripped),
    so a filename that needs no cleaning keeps its exact
    spelling."""
    if not text:
        return ""
    cleaned = text
    for rx in (_PART_RE, _PART_OF_RE):
        match = rx.search(cleaned)
        if match:
            cleaned = cleaned[:match.start()] + " " + cleaned[match.end():]
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\[\s*\]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.strip(" -_.,")


def _part_number_for_result(result: dict) -> tuple[int | None, bool]:
    """(part number, conflict) for one scanned book: the title
    tag's marker first, the filename's second. Both present
    and disagreeing is a conflict — the file's own numbering
    cannot be trusted."""
    title_num = _part_number(result.get("current_title") or "")
    file_num = _part_number(
        os.path.splitext(result.get("filename") or "")[0])
    if title_num is not None and file_num is not None \
            and title_num != file_num:
        return None, True
    if title_num is not None:
        return title_num, False
    return file_num, False


def _trusted_position(result: dict) -> str:
    """The series position the file states ITSELF: an "[N]"
    prefix in its title tag first, then a "[Series N]" hint in
    its filename or folder path. A position that only the
    lookup supplied is NOT trusted here — the Primal Hunter
    lesson was that runtime-based lookup picks flip between
    neighbouring books, so a lookup position must never split
    one book into "separate". (series_source cannot say where
    the position came from: resolve_series reports "lookup"
    whenever the lookup supplied any piece, even the series
    name for a position the file's own prefix already stated.)"""
    _bare, embedded = strip_title_prefix(
        result.get("current_title") or "")
    if embedded:
        return embedded
    stem = os.path.splitext(result.get("filename") or "")[0]
    _name, hint = parse_series_hint(stem)
    if hint:
        return hint
    for part in (result.get("current_folder") or "").split(os.sep):
        _name, hint = parse_series_hint(part)
        if hint:
            return hint
    return ""


def _book_identity(result: dict) -> tuple[str, str, str]:
    """One book's identity for folder classification: the
    author's order-insensitive key, the bare title with any
    part marker stripped (lowercased), and the series position
    — but only the position the file states itself (see
    _trusted_position). A lookup position is NOT trusted:
    two files whose positions differ only by lookup are
    treated as the same book (ambiguous) rather than split
    apart."""
    author = author_key(result.get("raw_author")
                        or result.get("author") or "")
    bare = _strip_part_marker(result.get("title") or "").lower()
    return (author, bare, _trusted_position(result))


def classify_folder_group(results: list[dict],
                          skipped: list[dict]) -> dict:
    """The verdict for one folder holding several audiobooks:
    {"verdict", "ambiguity", "parts"}.

    - "separate": every file has a title tag, the files split
      into >= 2 distinct book identities, and no two files
      share an identity. Each book's small fixes auto-apply.
    - "parts": ALL files share ONE identity AND part markers
      give distinct part numbers. "parts" is the ordered
      [(result, part_number)] list, lowest first.
    - "ambiguous": everything else — the group keeps the
      approval flag, and "ambiguity" says why in plain words
      (it rides as a second " · " segment after the folder
      count, so the live-count refresh keeps working and the
      explanation is never rewritten away).

    A file with no title tag, an unreadable file, two files
    sharing an identity without part markers, a file whose
    title and filename disagree on its part number, and a
    folder mixing a parts-subgroup with another book are all
    ambiguous: there is not enough information to decide, so
    a human decides.
    """
    def ambiguous(text: str) -> dict:
        return {"verdict": "ambiguous",
                "ambiguity": f"{_AMBIG_PREFIX} — {text}",
                "parts": []}

    if skipped:
        return ambiguous("one file in the folder couldn't be read")
    if any(not r.get("has_title_tag") for r in results):
        return ambiguous("one or more files have no title tag")
    infos: list[dict] = []
    for result in results:
        number, conflict = _part_number_for_result(result)
        if conflict:
            return ambiguous(
                "a file's title and filename disagree on its "
                "part number")
        bare = _strip_part_marker(result.get("title") or "")
        if not bare:
            return ambiguous("a file's title is only a part number")
        infos.append({"result": result, "part_number": number,
                      "identity": _book_identity(result)})
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for info in infos:
        groups.setdefault(info["identity"], []).append(info)
    if len(groups) >= 2:
        shared = [g for g in groups.values() if len(g) > 1]
        if shared:
            first = shared[0]
            if all(i["part_number"] is not None for i in first) \
                    and len({i["part_number"] for i in first}) \
                    == len(first):
                return ambiguous(
                    "this folder mixes parts of one book with "
                    "another book")
            return ambiguous("same title, no part numbers")
        return {"verdict": "separate", "ambiguity": "", "parts": []}
    numbers = [i["part_number"] for i in infos]
    if any(n is None for n in numbers):
        if all(n is None for n in numbers):
            return ambiguous("same title, no part numbers")
        return ambiguous(
            "some files have part numbers and some don't")
    if len(set(numbers)) != len(numbers):
        dup = None
        counts: dict[int, int] = {}
        for n in numbers:
            counts[n] = counts.get(n, 0) + 1
            if counts[n] > 1:
                dup = n
                break
        return ambiguous(f"two files both say Part {dup}")
    ordered = sorted(infos, key=lambda i: i["part_number"])
    return {"verdict": "parts", "ambiguity": "",
            "parts": [(i["result"], i["part_number"])
                      for i in ordered]}


def _build_combine_job(folder: str, parts: list[tuple[dict, int]],
                       output_dir: str) -> dict:
    """One combine job for a "parts" folder: the ordered part
    paths + numbers, the combined book's proposal (built from
    the first part's scan — its resolved series/author/title
    and tag fixes, with the part marker stripped from the
    title, the filename and the destination folder, so the
    merged book is "Dune" in Frank Herbert/Dune, not "Dune
    Part 1" in a "Dune Part 1" folder), and the identity the
    combine re-checks before merging.

    The title change is the marker strip itself: when the
    clean display title differs from the first part's current
    title, the proposal carries it as a title fix (and an
    album fix too, for a series book, mirroring scan_book's
    mirror rule). The combined destination's own gates are
    computed here: an existing destination file ("Already in
    Plex") or a destination folder already holding another
    audiobook both block the auto-combine and become the
    problem instead — the parts themselves are never counted
    as occupants."""
    ordered = sorted(parts, key=lambda item: item[1])
    base = ordered[0][0]
    part_paths = [r["path"] for r, _ in ordered]
    part_numbers = [n for _, n in ordered]
    clean_bare = _strip_part_marker(base.get("title") or "")
    position = base.get("series_position") or None
    display = build_mod.series_title_tag(clean_bare, position)
    clean_stem = _strip_part_marker(
        os.path.splitext(base.get("filename") or "")[0])
    if not clean_stem:
        clean_stem = plex_output.sanitise(clean_bare or "Book")
    clean_filename = clean_stem + ".m4b"
    # The destination folder is recomputed from the CLEAN bare
    # title, the same way scan_book computes it — the first
    # part's new_folder names the part ("Dune Part 1"), not the
    # book. Without a series name a series book's folder cannot
    # be computed, so the merged file stays in the parts'
    # folder (scan_book's guard, same rule).
    folder_author = base.get("author") or ""
    name = base.get("series") or ""
    dest_folder = None
    if folder_author and clean_bare and (position is None or name):
        meta = {"author": folder_author, "title": clean_bare,
                "series": name, "series_position": position or "",
                "year": base.get("year") or ""}
        dest_folder = os.path.dirname(
            plex_output.plex_output_path(output_dir, meta))
    if dest_folder is None:
        dest_folder = os.path.dirname(base["path"])
    destination = os.path.join(dest_folder, clean_filename)
    new_folder = None
    if os.path.realpath(dest_folder) != os.path.realpath(
            os.path.dirname(base["path"])):
        new_folder = os.path.relpath(dest_folder, output_dir)
    blocking: list[str] = []
    if os.path.exists(destination):
        blocking.append("Already in Plex")
    elif _count_audiobooks(dest_folder, exclude=part_paths) > 0:
        blocking.append(
            "Destination folder already holds an audiobook")
    change_set = {c for c in (base.get("changes") or [])
                  if c != "move"}
    new_title = base.get("new_title")
    if display != (base.get("current_title") or ""):
        new_title = display
        change_set.add("title")
    new_album = base.get("new_album")
    if position is not None and \
            display != (base.get("current_album") or "").strip():
        new_album = display
        change_set.add("album")
    if new_folder is not None:
        change_set.add("move")
    order = ["title", "album", "author", "albumsort", "genre", "move"]
    changes = [kind for kind in order if kind in change_set]
    proposal = {**base,
                "title": clean_bare,
                "new_title": new_title,
                "new_album": new_album,
                "changes": changes,
                "new_folder": new_folder,
                "filename": clean_filename,
                "destination": destination,
                "rel_path": os.path.relpath(destination, output_dir),
                "folder_file_count": len(ordered),
                "flag_reason": " · ".join(blocking),
                "needs_approval": bool(blocking)}
    identity = {
        "author_key": _book_identity(base)[0],
        "bare": _strip_part_marker(base.get("title") or "").lower(),
    }
    return {"paths": part_paths, "part_numbers": part_numbers,
            "proposal": proposal, "identity": identity}


def scan_output_dir(output_dir: str, lookup_fn=None,
                    categories: list[str] | None = None,
                    progress_fn=None, temp_dir: str | None = None,
                    processed_dir: str | None = None) -> dict:
    """Walk the completed folder for audiobooks (.m4b, .mp3 and
    .opus) and propose fixes.

    Returns {"scanned", "proposals" (books with changes, sorted
    by author/title), "already_fine", "skipped" (unreadable
    files with a plain reason and the raw ffprobe text as
    "technical_detail"), "books" (every readable book's
    series/author record, for the author-split flag and the
    per-series list), "combines" (one job per folder whose files
    are parts of a single audiobook — the parts' per-file
    proposals are
    replaced by the one combined book)}. Read-only — no file
    is touched. Dot-files (AppleDouble "._" clutter) are
    ignored, not scanned. progress_fn(done, total, stage),
    when given, is called after each book is scanned (stage
    "scanning") so a caller can show live progress.

    Multi-file folders are classified after scanning (see
    classify_folder_group): clearly separate books have the
    multi-file reason stripped from their proposals and
    auto-apply; ambiguous groups keep the flag with the
    ambiguity explained; parts groups lose their per-file
    proposals to the combine job, and the books list shows
    the combined book once, not the parts.
    """
    found: list[str] = []
    for root, dirs, files in os.walk(output_dir):
        dirs.sort()
        for name in sorted(files):
            if name.startswith("."):
                continue
            if os.path.splitext(name)[1].lower() not in (
                    ".m4b", ".mp3", ".opus"):
                continue
            found.append(os.path.join(root, name))
    counts: dict[str, int] = {}
    for path in found:
        folder = os.path.dirname(path)
        counts[folder] = counts.get(folder, 0) + 1
    scanned_results: dict[str, dict] = {}
    proposals: list[dict] = []
    skipped: list[dict] = []
    books: list[dict] = []
    for i, path in enumerate(found):
        result = scan_book(path, output_dir, lookup_fn,
                           folder_audiobook_count=counts[os.path.dirname(path)],
                           categories=categories,
                           temp_dir=temp_dir,
                           processed_dir=processed_dir)
        scanned_results[path] = result
        if result.get("skipped"):
            skipped.append({
                "path": path,
                "rel_path": os.path.relpath(path, output_dir),
                "filename": os.path.basename(path),
                "reason": result["skipped"],
                "technical_detail": result.get("skipped_detail")})
        else:
            books.append({
                "path": path,
                "rel_path": result["rel_path"],
                "title": result["title"],
                "author": result["author"],
                "raw_author": result.get("raw_author", ""),
                "series": result["series"],
                "series_position": result["series_position"],
            })
            # A salvaged book is a proposal even with no other
            # changes: the repair itself has to be placed.
            if result["changes"] or result.get("salvaged"):
                proposals.append(result)
        if progress_fn is not None:
            progress_fn(i + 1, len(found), "scanning")
    # Classify each folder holding several audiobooks. A
    # single-file folder needs no verdict: nothing shares it.
    by_folder: dict[str, list[str]] = {}
    for path in found:
        by_folder.setdefault(os.path.dirname(path), []).append(path)
    combines: list[dict] = []
    consumed_paths: set[str] = set()
    for folder in sorted(by_folder):
        paths = by_folder[folder]
        if len(paths) < 2:
            continue
        folder_results = [scanned_results[p] for p in paths
                          if not scanned_results[p].get("skipped")]
        folder_skipped = [s for s in skipped
                          if os.path.dirname(s["path"]) == folder]
        verdict = classify_folder_group(folder_results, folder_skipped)
        proposal_paths = {p["path"] for p in proposals
                          if os.path.dirname(p["path"]) == folder}
        if verdict["verdict"] == "separate":
            # Each book stands on its own: the multi-file
            # reason goes, the other gates (Already in Plex,
            # destination occupied) stay exactly as scanned.
            for result in folder_results:
                if result["path"] not in proposal_paths:
                    continue
                kept = [seg for seg in
                        (result.get("flag_reason") or "").split(" · ")
                        if seg and "multi_file_folder"
                        not in problem_reason_kinds(seg)]
                result["flag_reason"] = " · ".join(kept)
                result["needs_approval"] = bool(result["flag_reason"])
        elif verdict["verdict"] == "ambiguous":
            # The flag stays; the reason now also says WHY the
            # folder cannot be decided, as a second segment
            # after the count — the live-count refresh rewrites
            # only the count segment, never the explanation.
            for result in folder_results:
                if result["path"] not in proposal_paths:
                    continue
                reason = result.get("flag_reason") or ""
                result["flag_reason"] = (
                    reason + " · " + verdict["ambiguity"]
                    if reason else verdict["ambiguity"])
                result["needs_approval"] = True
        elif verdict["verdict"] == "parts":
            job = _build_combine_job(folder, verdict["parts"],
                                     output_dir)
            combines.append(job)
            for result, _number in verdict["parts"]:
                consumed_paths.add(result["path"])
    if consumed_paths:
        # The parts are folded into their combine jobs: their
        # per-file proposals go away, and the books list shows
        # each combined book once, not its parts.
        proposals = [p for p in proposals
                     if p["path"] not in consumed_paths]
        books = [b for b in books
                 if b["path"] not in consumed_paths]
        for job in combines:
            proposal = job["proposal"]
            books.append({
                "path": proposal["destination"],
                "rel_path": proposal["rel_path"],
                "title": proposal["title"],
                "author": proposal["author"],
                "raw_author": proposal.get("raw_author", ""),
                "series": proposal["series"],
                "series_position": proposal["series_position"],
            })
    proposals.sort(key=lambda p: (p["author"].lower(),
                                  p["title"].lower()))
    scanned = len(found)
    actioned = {p["path"] for p in proposals} | consumed_paths
    return {"scanned": scanned, "proposals": proposals,
            "already_fine": scanned - len(actioned) - len(skipped),
            "skipped": skipped, "books": books,
            "combines": combines}


def combine_parts(job: dict, output_dir: str, temp_dir: str,
                  processed_dir: str, log=None,
                  allow_overwrite: bool = False) -> dict:
    """Merge one parts group's files into a single .m4b, then
    move the parts to the Processed folder.

    The merged file is verified (duration within 2% of the
    sum of the parts, tags read back as expected) BEFORE any
    part moves, and the parts are moved — never deleted — to
    Processed/<Author>/<Book>/<filename> (a " (n)" suffix
    breaks a name collision). If anything fails at any step,
    every part is left (or put back) exactly where it was and
    no merged file is left behind, and the result carries the
    reason so the group can be flagged for approval instead.

    The Processed folder is required: if it is empty or unset
    there is nowhere safe for the parts to go, so the combine
    refuses outright. "Already in Plex" at retry time refuses
    too, unless allow_overwrite is set (an approve tap).

    Returns {"path", "ok", "applied", "destination"} on
    success (applied = the proposal's tag-fix kinds — the
    frontend reads the same shape as a small fix), or
    {"path", "ok": False, "reason"} on failure.
    """
    proposal = job.get("proposal") or {}
    paths = list(job.get("paths") or [])
    numbers = list(job.get("part_numbers") or [])
    destination = proposal.get("destination") or ""
    path = proposal.get("path") or (paths[0] if paths else "")
    processed = (processed_dir or "").strip()
    if not processed:
        return {"path": path, "ok": False,
                "reason": "Processed folder not set — parts can't "
                          "be moved after combining"}
    if not paths:
        return {"path": path, "ok": False,
                "reason": "Combine failed: the group has no files"}
    if not destination:
        return {"path": path, "ok": False,
                "reason": "Combine failed: no destination for the "
                          "merged book"}
    placed = False
    moved: list[tuple[str, str]] = []
    try:
        for part in paths:
            if not os.path.isfile(part):
                return {"path": path, "ok": False,
                        "reason": f"Part file is gone: "
                                  f"{os.path.basename(part)}"}
        # The group is re-checked before merging: a part whose
        # title or author changed since the scan no longer
        # belongs to this book, so the combine stops.
        identity = job.get("identity") or {}
        for part in paths:
            tags = _tags(part)
            bare = strip_title_prefix(
                tags["title"] or os.path.splitext(
                    os.path.basename(part))[0])[0]
            clean = _strip_part_marker(bare).lower()
            if author_key(tags["author"] or "") \
                    != identity.get("author_key") \
                    or clean != identity.get("bare"):
                return {"path": path, "ok": False,
                        "reason": "Changed since scan."}
        if os.path.exists(destination) and not allow_overwrite:
            return {"path": path, "ok": False,
                    "reason": "Already in Plex"}
        infos = []
        for part in paths:
            infos.append(build_mod.probe(part))
        if numbers and sorted(numbers) != list(
                range(min(numbers), max(numbers) + 1)):
            if log is not None:
                log("build", "WARN",
                    f"Part numbers for "
                    f"{proposal.get('title') or 'book'} are "
                    f"{', '.join(str(n) for n in sorted(numbers))} "
                    f"— combining anyway")
        merged_chapters: list[dict] = []
        offset = 0.0
        for info in infos:
            for chapter in build_mod.probe_chapters(info["path"]):
                merged_chapters.append({
                    "title": chapter.get("title", ""),
                    "start_sec": offset + chapter.get("start_sec", 0.0),
                    "length_sec": chapter.get("length_sec", 0.0)})
            offset += info["duration"]
        metadata = {
            "title": proposal.get("title") or "",
            "series_position": proposal.get("series_position") or None,
            "author": proposal.get("author") or "",
            "genre": proposal.get("new_genre")
                     or proposal.get("current_genre") or "",
            "year": proposal.get("year") or "",
            "series": proposal.get("series") or "",
        }
        staging = build_mod.merge_parts_m4b(
            infos, metadata, merged_chapters,
            os.path.join(temp_dir, "batch-combine.m4b"),
            temp_dir, log=log)
        try:
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            build_mod.move_file(staging["output_path"], destination)
        except Exception:
            if os.path.exists(staging["output_path"]):
                os.remove(staging["output_path"])
            raise
        placed = True
        # Only now, with the merged book verified and in
        # place, do the parts move — to Processed, never
        # deleted.
        author_folder = plex_output.sanitise(
            proposal.get("author") or "Unknown Author")
        book_folder = plex_output.sanitise(
            proposal.get("title") or "Unknown Book")
        dest_dir = os.path.join(processed, author_folder,
                                book_folder)
        os.makedirs(dest_dir, exist_ok=True)
        for part in paths:
            part_dest = os.path.join(dest_dir,
                                     os.path.basename(part))
            if os.path.exists(part_dest):
                stem, ext = os.path.splitext(
                    os.path.basename(part))
                n = 2
                while os.path.exists(part_dest):
                    part_dest = os.path.join(
                        dest_dir, f"{stem} ({n}){ext}")
                    n += 1
            build_mod.move_file(part, part_dest)
            moved.append((part, part_dest))
    except Exception as exc:
        # Roll back: any part already moved goes back, and a
        # merged file already placed is removed, so the folder
        # is exactly as it was.
        for src, dest in reversed(moved):
            try:
                build_mod.move_file(dest, src)
            except Exception:
                if log is not None:
                    log("build", "ERROR",
                        f"Rollback failed for {src}: the part is "
                        f"still at {dest}")
        if placed:
            try:
                os.remove(destination)
            except OSError:
                pass
        # A failure whose text carries a verbatim ffprobe dump
        # gets the plain wording + technical detail, like a
        # skipped file; other failures (codec mismatch, move
        # errors) are already one line and stay as they are.
        if "ffprobe" in str(exc):
            plain, raw = plain_unreadable_reason(exc)
            return {"path": path, "ok": False, "reason": plain,
                    "technical_detail": f"Combine failed: {raw}"}
        return {"path": path, "ok": False,
                "reason": f"Combine failed: {exc}"}
    if log is not None:
        log("build", "INFO",
            f"Combined {len(paths)} parts into "
            f"{os.path.basename(destination)}; parts moved to "
            f"Processed")
    return {"path": path, "ok": True,
            "applied": list(proposal.get("changes") or []),
            "destination": destination}


def _apply_salvaged_row(row: dict, output_dir: str, temp_dir: str,
                        log=None, allow_overwrite: bool = False,
                        processed_dir: str | None = None) -> dict:
    """Apply a salvaged row: the repaired copy replaces the
    corrupt original, and the original moves to Processed.

    Safe order, so a failure never leaves the book half-done:
    the repaired (and retagged, when the row has tag fixes)
    file is placed next to the destination under a
    ".salvage-tmp" name and verified there (probe + tags read
    back); only then does the original move to Processed, and
    only then is the verified file renamed into place. Any
    failure before the original moves leaves everything
    exactly as it was; a failure after it moves the original
    back. The original is NEVER deleted. A repaired copy left
    over from the scan is reused when it is still there,
    otherwise the repair is re-run from the original (so an
    approval tap days later still works after a restart or a
    temp cleanup).

    Returns the same shape as apply_row.
    """
    path = (row.get("path") or "")
    salvaged = row.get("salvaged") or {}
    temp_path = salvaged.get("temp_path") or ""
    processed = (processed_dir or "").strip()
    if not path or not _is_inside(output_dir, path):
        return {"path": path, "ok": False,
                "reason": "Outside Plex folder."}
    if not os.path.isfile(path):
        return {"path": path, "ok": False, "reason": "File is gone."}
    if not processed:
        return {"path": path, "ok": False,
                "reason": "Processed folder not set — the original "
                          "has nowhere safe to go after the repair"}
    current_folder = os.path.relpath(os.path.dirname(path), output_dir)
    if current_folder != (row.get("current_folder") or ""):
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    # The repaired copy: reuse the scan's temp file when it is
    # still there, else repair again from the original.
    if not temp_path or not os.path.isfile(temp_path):
        try:
            fresh = build_mod.salvage_moov(path, temp_dir, log=log)
        except Exception:
            fresh = None
        if fresh is None:
            return {"path": path, "ok": False,
                    "reason": _DAMAGED_PLAIN,
                    "technical_detail": "Salvage failed: the file "
                                        "could not be repaired"}
        temp_path = fresh["temp_path"]
        salvaged = fresh
    # The repaired file's tags must still match what the scan
    # saw — a retag since the scan means the row no longer
    # applies. (The original itself cannot be read, so it is
    # checked by existence + folder above, not by tags.)
    tags = _tags(temp_path)
    current_title = tags["title"] or os.path.splitext(
        os.path.basename(path))[0]
    if current_title != (row.get("current_title") or ""):
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    if "raw_author" in row and \
            (row.get("raw_author") or "") != tags["album_artist"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    if "current_genre" in row and \
            (row.get("current_genre") or "") != tags["genre"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    if "current_album_sort" in row and \
            (row.get("current_album_sort") or "") != tags["album_sort"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    if "current_album" in row and \
            (row.get("current_album") or "") != tags["album"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    destination = row.get("destination") or None
    final = destination or path
    if final != path and os.path.exists(final) and not allow_overwrite:
        return {"path": path, "ok": False,
                "reason": "Already in Plex."}
    new_title = row.get("new_title") or None
    new_album = row.get("new_album") or None
    new_artist = row.get("new_artist") or None
    new_artist_sort = row.get("new_artist_sort") or None
    new_genre = row.get("new_genre") or None
    new_album_sort = row.get("new_album_sort") or None
    retag_title = (new_title
                   if new_title and new_title != current_title
                   else None)
    needs_retag = (retag_title is not None or new_album is not None
                   or new_artist is not None
                   or new_artist_sort is not None
                   or new_genre is not None
                   or new_album_sort is not None)
    placed_tmp = final + ".salvage-tmp"
    staging = None
    moved_original_to = None
    try:
        os.makedirs(os.path.dirname(final) or ".", exist_ok=True)
        if needs_retag:
            os.makedirs(temp_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                    prefix="batch-retitle-", suffix=".m4b",
                    dir=temp_dir, delete=False) as tmp:
                staging = tmp.name
            build_mod.rewrite_title_tag(
                temp_path, retag_title or current_title, staging,
                temp_dir, log=log, artist=new_artist,
                artist_sort=new_artist_sort, genre=new_genre,
                album_sort=new_album_sort,
                series_name=row.get("series") or None,
                series_position=row.get("series_position") or None)
            build_mod.move_file(staging, placed_tmp)
            staging = None
        else:
            build_mod.move_file(temp_path, placed_tmp)
            temp_path = None
        # Verify the placed file before the original moves: a
        # sane duration and the expected title tag.
        placed_info = build_mod.probe(placed_tmp)
        if placed_info["duration"] <= 0:
            raise build_mod.BuildError(
                f"Repaired file has no duration: {placed_tmp}")
        placed_tags = _tags(placed_tmp)
        expected_title = retag_title or current_title
        if (placed_tags["title"] or "") != expected_title:
            raise build_mod.BuildError(
                f"Repaired file title reads "
                f"{placed_tags['title']!r}, expected "
                f"{expected_title!r}")
        # Only now does the original move — to Processed, never
        # deleted — then the verified file takes its place.
        author_folder = plex_output.sanitise(
            row.get("author") or "Unknown Author")
        book_folder = plex_output.sanitise(
            row.get("title") or "Unknown Book")
        dest_dir = os.path.join(processed, author_folder,
                                book_folder)
        os.makedirs(dest_dir, exist_ok=True)
        original_dest = os.path.join(dest_dir,
                                     os.path.basename(path))
        if os.path.exists(original_dest):
            stem, ext = os.path.splitext(os.path.basename(path))
            n = 2
            while os.path.exists(original_dest):
                original_dest = os.path.join(
                    dest_dir, f"{stem} ({n}){ext}")
                n += 1
        build_mod.move_file(path, original_dest)
        moved_original_to = original_dest
        build_mod.move_file(placed_tmp, final)
        placed_tmp = None
        # Read back at the destination, as placed — a failure
        # here still rolls the original back (except below).
        final_tags = _tags(final)
        if (final_tags["title"] or "") != (new_title or current_title):
            raise build_mod.BuildError(
                "the placed file's title does not read back as "
                "expected")
    except Exception as exc:
        if log is not None:
            log("build", "ERROR",
                f"Salvaged repair failed for {path}: {exc}")
        if moved_original_to is not None:
            try:
                build_mod.move_file(moved_original_to, path)
            except Exception:
                if log is not None:
                    log("build", "ERROR",
                        f"Rollback failed for {path}: the original "
                        f"is still at {moved_original_to}")
        for leftover in (placed_tmp, staging):
            if leftover and os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
        if "ffprobe" in str(exc):
            plain, raw = plain_unreadable_reason(exc)
            return {"path": path, "ok": False, "reason": plain,
                    "technical_detail": f"Repair failed: {raw}"}
        return {"path": path, "ok": False,
                "reason": f"Repair failed: {exc}"}
    finally:
        # The scan's temp copy is consumed (moved or retagged
        # from); remove it when it is still sitting there.
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
    # The title read-back at the destination already passed
    # inside the try (a failure there rolled the original
    # back); this is just the applied-kinds record.
    applied: list[str] = []
    if retag_title is not None:
        applied.append("title")
    if new_album is not None:
        applied.append("album")
    if new_artist is not None or new_artist_sort is not None:
        applied.append("author")
    if new_genre is not None:
        applied.append("genre")
    if new_album_sort is not None:
        applied.append("albumsort")
    if final != path:
        applied.append("move")
    if log is not None:
        log("build", "INFO",
            f"Salvaged repair placed for {path} "
            f"({', '.join(applied) or 'repair only'}) -> {final}; "
            f"original moved to Processed")
    return {"path": path, "ok": True, "applied": applied,
            "destination": final}


def apply_row(row: dict, output_dir: str, temp_dir: str,
              log=None, allow_overwrite: bool = False,
              processed_dir: str | None = None) -> dict:
    """Apply one scanned row, after re-validating it at apply time.

    The file must still exist, still be inside the completed
    folder, and its current title tag and folder must still match
    what the scan saw — otherwise the row is skipped ("Changed
    since scan.") and nothing is written. The same re-validation
    covers the album, genre and ALBUMSORT values the scan saw. A
    title fix is a stream-copy retag to a staging file, then
    move_file() to the final path (the new folder when a move was
    proposed, else the file's own path); a move-only row is just
    move_file(). An album-only fix retags with the current
    (already prefixed) title, which is what writes the album
    mirror. A move refuses when the destination already exists, unless
    ``allow_overwrite`` is set — that is only ever set by the
    approve path, i.e. after his explicit approval. A move never
    deletes folders — an emptied old folder stays in place. A
    row carrying "combine_paths" is not a single book at all:
    it is a parts group, dispatched to combine_parts before any
    of the single-book re-validation (``processed_dir`` names
    where the parts go afterwards). A converting source (.mp3 or
    .opus) is always retagged, even for a move-only fix: the
    retag writes .m4b staging, so a fixed file lands as .m4b,
    never as an .mp3/.opus filename holding an .m4b stream.

    Returns {"path", "ok": True, "applied": [...],
    "destination": final_path} or {"path", "ok": False,
    "reason": ...} — a failure whose text carries a verbatim
    ffprobe dump also carries "technical_detail" with the raw
    text, and the reason is the plain wording instead.
    """
    if row.get("combine_paths"):
        return combine_parts(
            {"paths": row.get("combine_paths") or [],
             "part_numbers": row.get("combine_part_numbers") or [],
             "proposal": row,
             "identity": {
                 "author_key": author_key(
                     row.get("raw_author") or row.get("author") or ""),
                 "bare": _strip_part_marker(
                     row.get("title") or "").lower()}},
            output_dir, temp_dir, processed_dir or "", log=log,
            allow_overwrite=allow_overwrite)
    if row.get("salvaged"):
        return _apply_salvaged_row(
            row, output_dir, temp_dir, log=log,
            allow_overwrite=allow_overwrite,
            processed_dir=processed_dir)
    path = (row.get("path") or "")
    if not path or not _is_inside(output_dir, path):
        return {"path": path, "ok": False,
                "reason": "Outside Plex folder."}
    if not os.path.isfile(path):
        return {"path": path, "ok": False, "reason": "File is gone."}
    tags = _tags(path)
    current_title = (tags["title"] or
                     os.path.splitext(os.path.basename(path))[0])
    if current_title != (row.get("current_title") or ""):
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    current_folder = os.path.relpath(os.path.dirname(path), output_dir)
    if current_folder != (row.get("current_folder") or ""):
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    # The tag values the scan saw must still be the file's — a
    # retag since the scan means the row no longer applies.
    # (Only checked when the row carries the field, so rows from
    # before these fields existed are not falsely rejected.)
    if "raw_author" in row and \
            (row.get("raw_author") or "") != tags["album_artist"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    if "current_genre" in row and \
            (row.get("current_genre") or "") != tags["genre"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    if "current_album_sort" in row and \
            (row.get("current_album_sort") or "") != tags["album_sort"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    if "current_album" in row and \
            (row.get("current_album") or "") != tags["album"]:
        return {"path": path, "ok": False,
                "reason": "Changed since scan."}
    new_title = row.get("new_title") or None
    new_album = row.get("new_album") or None
    new_artist = row.get("new_artist") or None
    new_artist_sort = row.get("new_artist_sort") or None
    new_genre = row.get("new_genre") or None
    new_album_sort = row.get("new_album_sort") or None
    destination = row.get("destination") or None
    if destination and not _is_inside(output_dir, destination):
        return {"path": path, "ok": False,
                "reason": "Outside Plex folder."}
    final = destination or path
    if final != path and os.path.exists(final) and not allow_overwrite:
        return {"path": path, "ok": False,
                "reason": "Already in Plex."}
    applied: list[str] = []
    try:
        retag_title = (new_title
                       if new_title and new_title != current_title
                       else None)
        needs_retag = (retag_title is not None or new_album is not None
                       or new_artist is not None
                       or new_artist_sort is not None
                       or new_genre is not None
                       or new_album_sort is not None
                       # A converting file (.mp3 or .opus) with a
                       # move is retagged too: the retag writes
                       # .m4b staging, so the fixed file lands as
                       # .m4b — a plain move would leave an .m4b
                       # stream in an .mp3/.opus name.
                       or (os.path.splitext(path)[1].lower()
                           in (".mp3", ".opus")
                           and final != path))
        if needs_retag:
            os.makedirs(temp_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                    prefix="batch-retitle-", suffix=".m4b",
                    dir=temp_dir, delete=False) as tmp:
                staging = tmp.name
            try:
                build_mod.rewrite_title_tag(
                    path, retag_title or current_title, staging,
                    temp_dir, log=log, artist=new_artist,
                    artist_sort=new_artist_sort, genre=new_genre,
                    album_sort=new_album_sort,
                    series_name=row.get("series") or None,
                    series_position=row.get("series_position") or None)
                if final != path:
                    os.makedirs(os.path.dirname(final), exist_ok=True)
                build_mod.move_file(staging, final)
            finally:
                if os.path.exists(staging):
                    try:
                        os.remove(staging)
                    except OSError:
                        pass
            if final != path:
                # The retagged copy is now at the destination; the
                # original is superseded — remove it. (The move
                # above only moved the staging file; the source
                # would otherwise be left behind as a duplicate.)
                os.remove(path)
            if retag_title is not None:
                applied.append("title")
            if new_album is not None:
                applied.append("album")
            if new_artist is not None or new_artist_sort is not None:
                applied.append("author")
            if new_genre is not None:
                applied.append("genre")
            if new_album_sort is not None:
                applied.append("albumsort")
            if final != path:
                applied.append("move")
        elif final != path:
            os.makedirs(os.path.dirname(final), exist_ok=True)
            build_mod.move_file(path, final)
            applied.append("move")
        else:
            return {"path": path, "ok": False,
                    "reason": "Nothing to change."}
    except Exception as exc:
        if log is not None:
            log("build", "ERROR",
                f"Batch update failed for {path}: {exc}")
        # A failure whose text carries a verbatim ffprobe dump
        # gets the plain wording + technical detail, like a
        # skipped file; other failures are already one line and
        # stay as they are.
        if "ffprobe" in str(exc):
            plain, raw = plain_unreadable_reason(exc)
            return {"path": path, "ok": False, "reason": plain,
                    "technical_detail": f"Apply failed: {raw}"}
        return {"path": path, "ok": False,
                "reason": f"Apply failed: {exc}"}
    if log is not None:
        log("build", "INFO",
            f"Batch update applied to {path} "
            f"({', '.join(applied)}) -> {final}")
    return {"path": path, "ok": True, "applied": applied,
            "destination": final}


def already_applied_kinds(row: dict, output_dir: str) -> list[str] | None:
    """The applied kinds for a row whose proposed fix is ALREADY
    in place at its final location, else None. This is the
    reconciliation check for scan states saved before approve
    resolutions were persisted: the user approved the card
    in-session (file moved + retagged) but the card stayed in
    the saved state, so a later Approve fails ("File is gone.")
    and the card would need re-tapping. A row that really is
    already fixed reports its kinds instead of failing.

    Final location is the row's destination when a move was
    proposed, else its path. A proposed move only counts when
    the source is gone — that is what protects "Already in
    Plex" rows, whose destination copy may already carry the
    right tags while the root copy still needs a home. Every
    proposed new value is checked against the file's current
    tags, with the same comparisons scan_book uses; any
    mismatch returns None. A row proposing nothing returns
    None. Kind order matches apply_row (title, album, author,
    genre, albumsort, move)."""
    if not isinstance(row, dict):
        return None
    path = row.get("path") or ""
    destination = row.get("destination") or None
    final = destination or path
    if not final or not _is_inside(output_dir, final):
        return None
    if not os.path.isfile(final):
        return None
    moved = bool(destination) and destination != path
    if moved and os.path.exists(path):
        return None
    tags = _tags(final)
    kinds: list[str] = []
    new_title = row.get("new_title")
    if new_title is not None and \
            new_title != (row.get("current_title") or ""):
        if (tags["title"] or "") != new_title:
            return None
        kinds.append("title")
    new_album = row.get("new_album")
    if new_album is not None and \
            (row.get("current_album") or "").strip() != new_album:
        if (tags["album"] or "").strip() != new_album:
            return None
        kinds.append("album")
    new_artist = row.get("new_artist")
    new_artist_sort = row.get("new_artist_sort")
    artist_change = (
        (new_artist is not None
         and new_artist != (row.get("raw_author") or ""))
        or (new_artist_sort is not None
            and (row.get("current_artist_sort") or "").strip().lower()
            != new_artist_sort.strip().lower()))
    if artist_change:
        if new_artist is not None and \
                new_artist != (row.get("raw_author") or ""):
            if (tags["album_artist"] or "") != new_artist:
                return None
        if new_artist_sort is not None and \
                (row.get("current_artist_sort") or "").strip().lower() \
                != new_artist_sort.strip().lower():
            if (tags["artist_sort"] or "").strip().lower() \
                    != new_artist_sort.strip().lower():
                return None
        kinds.append("author")
    new_genre = row.get("new_genre")
    if new_genre is not None:
        current_genres = {g.lower() for g in
                          parse_genres(row.get("current_genre") or "")}
        wanted_genres = {g.lower() for g in parse_genres(new_genre)}
        if current_genres != wanted_genres:
            if {g.lower() for g in
                    parse_genres(tags["genre"] or "")} != wanted_genres:
                return None
            kinds.append("genre")
    new_album_sort = row.get("new_album_sort")
    if new_album_sort is not None and \
            (row.get("current_album_sort") or "").strip() \
            != new_album_sort:
        if (tags["album_sort"] or "").strip() != new_album_sort:
            return None
        kinds.append("albumsort")
    if moved:
        kinds.append("move")
    if row.get("salvaged"):
        # A salvaged repair with no tag/folder fix proposes
        # nothing else — but the repair itself is the fix, so an
        # already-applied one must still report its kinds (which
        # may be empty) instead of None. The final file must
        # probe clean and carry the title the scan saw, and a
        # moved original must be gone. (The tag comparisons
        # above already ran against the final file; a corrupt
        # original still in place reads no tags, so any proposed
        # value would have returned None already.)
        if moved and os.path.exists(path):
            return None
        try:
            final_info = build_mod.probe(final)
        except Exception:
            return None
        if final_info["duration"] <= 0:
            return None
        if (tags["title"] or "") != (row.get("current_title") or ""):
            return None
        return kinds
    if not kinds:
        return None
    return kinds


def problem_reason_kinds(reason: str) -> list[str]:
    """The reason kinds inside a needs-approval problem's reason
    string (several can be joined with " · "): "multi_file_folder"
    ("Shares a folder with N other audiobooks" — or the older
    "Folder holds N audiobooks", still matched for states
    saved before the reword), "destination_exists"
    (Already in Plex), "destination_occupied" (Destination folder
    already holds an audiobook). Anything else is "other". A
    failed apply or unreadable file carries no reason kind —
    those are flags, not approvals."""
    kinds: list[str] = []
    if "Folder holds" in reason or "Shares a folder with" in reason:
        kinds.append("multi_file_folder")
    if "Already in Plex" in reason:
        kinds.append("destination_exists")
    if "Destination folder already holds an audiobook" in reason:
        kinds.append("destination_occupied")
    return kinds


def summarize_results(applied: list[dict], problems: list[dict],
                      already_fine: int, scanned: int = 0) -> dict:
    """Counts-only summary of a finished scan, derived from the
    same lists the tab renders: {"scanned", "fixed": {"total",
    "title", "album", "author", "albumsort", "genre", "move"}
    (each kind counted once per book it was applied to),
    "needs_approval":
    {"total", "multi_file_folder", "destination_exists",
    "destination_occupied", "other"} (a problem with several
    reasons counts once in each kind it carries), "failed"
    (flagged, non-actionable problems), "already_fine"}. No
    per-book detail — the summary is what the tab shows first."""
    fixed = {"total": len(applied), "title": 0, "album": 0,
             "author": 0, "albumsort": 0, "genre": 0, "move": 0}
    for row in applied:
        for kind in row.get("applied") or []:
            if kind in fixed:
                fixed[kind] += 1
    needs = {"total": 0, "multi_file_folder": 0,
             "destination_exists": 0, "destination_occupied": 0,
             "other": 0}
    failed = 0
    for problem in problems:
        if problem.get("failed"):
            failed += 1
            continue
        needs["total"] += 1
        # Stable kinds from the scan when the problem carries
        # them; old states (saved before reason_kinds) fall back
        # to matching the reason text.
        kinds = problem.get("reason_kinds") or problem_reason_kinds(
            problem.get("reason") or problem.get("flag_reason") or "")
        if not kinds:
            kinds = ["other"]
        for kind in kinds:
            needs[kind] += 1
    return {"scanned": scanned, "fixed": fixed,
            "needs_approval": needs, "failed": failed,
            "already_fine": already_fine}


def run_scan(output_dir: str, temp_dir: str, lookup_fn=None,
             log=None, categories: list[str] | None = None,
             progress_fn=None, counts_fn=None,
             processed_dir: str | None = None) -> dict:
    """One-button scan: walk the completed folder, auto-apply the
    small fixes, and flag the rest as problems for approval.

    Returns {"scanned", "applied" (rows that were fixed, with
    their "applied" list), "already_fine", "problems" (flagged
    proposals with "reason" + "can_approve", plus unreadable
    files and failed applies with can_approve False and
    "failed" True — flagged, never actionable), "summary"
    (counts-only, see summarize_results), "author_splits"
    (authors appearing in two forms across the library, with
    "author_split_note"), "series_list" (every series found,
    with its books in reading order, for building Plex
    collections by hand)}. A small fix that fails mid-apply
    becomes a flagged failure (can_approve False, "failed"
    True) — the file is left exactly as it was, with no
    Approve/Deny offered. progress_fn(done, total, stage), when
    given, is called as books are scanned (stage "scanning")
    and as fixes are applied (stage "applying") so a caller can
    show live progress.
    counts_fn(applied, problems, already_fine, fix_total,
    fix_remaining), when given, is called with the live fix
    summary counts: once when the collection phase finishes
    (already_fine is known then, even though no fix has been
    applied yet) and after every proposal is applied or flagged,
    so a caller can show the counts climbing while the detail
    lists still wait for the end. fix_total is the number of
    proposals that will actually be auto-fixed, plus the
    combine jobs that will actually run (needs_approval
    proposals and blocked combines are flagged, never fixed, so
    they are not in it); fix_remaining is fix_total minus the
    fixable items processed so far (applied OK or failed — a
    failed apply becomes a problem, but the file is no longer
    left to fix in this pass), so it counts down to 0 as the
    applying stage proceeds. The return also carries
    "fix_total". A combine whose destination is blocked or
    whose Processed folder is unset becomes an actionable
    problem (can_approve True, carrying "combine_paths" +
    "combine_part_numbers") — an Approve tap retries the
    combine, rather than a dead flag.
    """
    collected = scan_output_dir(output_dir, lookup_fn,
                                categories=categories,
                                progress_fn=progress_fn,
                                temp_dir=temp_dir,
                                processed_dir=processed_dir)
    applied: list[dict] = []
    problems: list[dict] = []
    # Salvages are logged here so Logs keeps the record (file,
    # what was patched) even if the row later needs approval.
    if log is not None:
        for proposal in collected["proposals"]:
            salvaged = proposal.get("salvaged")
            if not salvaged:
                continue
            log("batch-update", "INFO",
                f"Salvaged {proposal.get('rel_path')}: repaired "
                f"copy verifies, patches "
                + ", ".join(f"@{off} {old}->{new}"
                            for off, old, new
                            in salvaged.get("patches") or []))
    applied: list[dict] = []
    problems: list[dict] = []
    problems: list[dict] = []
    # Proposals that will actually be auto-fixed, plus the
    # combine jobs that will actually run: the needs_approval
    # ones are flagged, never fixed, and a combine is only
    # runnable when its destination is not blocked and a
    # Processed folder is set for the parts to go to.
    processed_ok = bool((processed_dir or "").strip())
    fix_total = sum(1 for p in collected["proposals"]
                    if not p["needs_approval"])
    fix_total += sum(1 for job in collected["combines"]
                     if not job["proposal"]["needs_approval"]
                     and processed_ok)
    fix_done = 0
    for item in collected["skipped"]:
        # The raw detail goes to the log (full errors live in
        # Logs, not on main pages); the card shows the plain
        # reason, the detail rides behind its toggle.
        if log is not None:
            log("batch-update", "ERROR",
                f"Scan skipped unreadable file {item['path']}: "
                f"{item.get('technical_detail') or item['reason']}")
        problems.append({
            "path": item["path"], "rel_path": item["rel_path"],
            "filename": item["filename"], "author": "",
            "title": os.path.splitext(item["filename"])[0],
            "current_title": "", "new_title": None,
            "current_folder": os.path.relpath(
                os.path.dirname(item["path"]), output_dir),
            "new_folder": None, "destination": None,
            "series": "", "series_position": "", "series_source": "none",
            "changes": [], "raw_author": "", "current_artist_sort": "",
            "new_artist": None, "new_artist_sort": None,
            "current_album_sort": "", "new_album_sort": None,
            "current_genre": "", "new_genre": None,
            "folder_file_count": 0,
            "flag_reason": item["reason"],
            "reason": item["reason"], "can_approve": False,
            "failed": True,
            "technical_detail": item.get("technical_detail"),
            "reason_kinds": problem_reason_kinds(item["reason"]),
        })
    if counts_fn is not None:
        # Collection is done: already_fine is known now, before
        # any fix has been applied. Nothing is left to fix yet —
        # remaining starts at the fixable total.
        counts_fn(0, len(problems), collected["already_fine"],
                  fix_total, fix_total)
    for proposal in collected["proposals"]:
        if proposal["needs_approval"]:
            problems.append({**proposal,
                             "reason": proposal["flag_reason"],
                             "can_approve": True,
                             "reason_kinds": problem_reason_kinds(
                                 proposal["flag_reason"])})
            if progress_fn is not None:
                progress_fn(collected["scanned"],
                            collected["scanned"], "applying")
            if counts_fn is not None:
                counts_fn(len(applied), len(problems),
                          collected["already_fine"],
                          fix_total, fix_total - fix_done)
            continue
        result = apply_row(proposal, output_dir, temp_dir, log=log,
                           processed_dir=processed_dir)
        if result.get("ok"):
            applied.append({**proposal, "applied": result["applied"],
                            "destination": result["destination"]})
        else:
            # A failed apply is a flag, not an approval: the
            # file is left as it was, and no Approve/Deny is
            # offered for it. "failed" marks it distinctly from
            # the needs-approval problems.
            problems.append({**proposal, "reason": result["reason"],
                             "can_approve": False, "failed": True,
                             "technical_detail": result.get(
                                 "technical_detail"),
                             "reason_kinds": problem_reason_kinds(
                                 result["reason"])})
        # A fixable proposal has been processed either way —
        # applied OK or failed (now a problem) — so one fewer
        # file is left to fix.
        fix_done += 1
        if progress_fn is not None:
            progress_fn(collected["scanned"],
                        collected["scanned"], "applying")
        if counts_fn is not None:
            counts_fn(len(applied), len(problems),
                      collected["already_fine"],
                      fix_total, fix_total - fix_done)
    # Parts groups, combined alongside the small fixes. A
    # combine whose destination is blocked, or whose Processed
    # folder is unset, becomes an actionable problem — an
    # Approve tap retries the combine (see apply_row).
    for job in collected["combines"]:
        proposal = job["proposal"]
        if proposal["needs_approval"] or not processed_ok:
            if proposal["needs_approval"]:
                reason = proposal["flag_reason"]
            else:
                reason = ("Processed folder not set — parts can't "
                          "be moved after combining")
            problems.append({**proposal, "reason": reason,
                             "can_approve": True,
                             "reason_kinds": problem_reason_kinds(reason),
                             "combine_paths": job["paths"],
                             "combine_part_numbers": job["part_numbers"]})
            if progress_fn is not None:
                progress_fn(collected["scanned"],
                            collected["scanned"], "applying")
            if counts_fn is not None:
                counts_fn(len(applied), len(problems),
                          collected["already_fine"],
                          fix_total, fix_total - fix_done)
            continue
        result = combine_parts(job, output_dir, temp_dir,
                               processed_dir, log=log)
        if result.get("ok"):
            applied.append({**proposal, "applied": result["applied"],
                            "destination": result["destination"]})
        else:
            # A failed combine is an actionable problem, not a
            # dead flag: the parts are exactly where they were,
            # and an Approve tap retries the merge.
            problems.append({**proposal, "reason": result["reason"],
                             "can_approve": True,
                             "technical_detail": result.get(
                                 "technical_detail"),
                             "reason_kinds": problem_reason_kinds(
                                 result["reason"]),
                             "combine_paths": job["paths"],
                             "combine_part_numbers": job["part_numbers"]})
        fix_done += 1
        if progress_fn is not None:
            progress_fn(collected["scanned"],
                        collected["scanned"], "applying")
        if counts_fn is not None:
            counts_fn(len(applied), len(problems),
                      collected["already_fine"],
                      fix_total, fix_total - fix_done)
    # Authors in two forms across the library, grouped by an
    # order-insensitive key on the Album Artist tag AS READ
    # (before the auto-fix). The fix itself already ran above;
    # this flag is the record of the split, with the Plex caveat.
    groups: dict[str, dict] = {}
    for book in collected["books"]:
        raw = (book.get("raw_author") or "").strip()
        if not raw:
            continue
        key = author_key(raw)
        if not key:
            continue
        group = groups.setdefault(key, {"forms": set(),
                                        "canonicals": []})
        group["forms"].add(raw)
        canonical = canonical_author(raw)
        group["canonicals"].append(canonical or raw)
    author_splits: list[dict] = []
    for key in sorted(groups):
        group = groups[key]
        if len(group["forms"]) > 1:
            author_splits.append({
                "key": key,
                "forms": sorted(group["forms"]),
                "canonical": _most_common(group["canonicals"]),
            })
    return {"scanned": collected["scanned"], "applied": applied,
            "already_fine": collected["already_fine"],
            "problems": problems,
            "summary": summarize_results(
                applied, problems, collected["already_fine"],
                scanned=collected["scanned"]),
            "fix_total": fix_total,
            "author_splits": author_splits,
            "author_split_note":
                AUTHOR_SPLIT_NOTE if author_splits else "",
            "series_list": group_series(collected["books"])}
