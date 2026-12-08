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
      1. a folder that holds multiple audiobooks, and
      2. anything majorly destructive — here, that is a move
         whose destination already exists (approving overwrites
         the file already there).
  * Unreadable files are flagged too (no approve — there is
    nothing to apply), as is a move into a folder that already
    holds another audiobook.
  * Tag and folder fixes only — no re-encoding, no conversion, no
    normal build. A tag fix is a stream-copy retag
    (build.rewrite_title_tag); a folder fix is build.move_file(),
    the cross-device-safe move. A move never deletes folders: an
    old folder left empty stays in place.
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
                           "sort_albumartist"),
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


def _count_m4b(folder: str) -> int:
    """Audiobooks (.m4b, not dot-files) sitting in one folder."""
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    return sum(1 for n in names
               if not n.startswith(".")
               and os.path.splitext(n)[1].lower() == ".m4b")


def _folder_reason(live_count: int) -> str:
    """Safety-flag wording for the multi-file gate: how many
    OTHER audiobooks share this book's folder, naming the unit
    (.m4b — other file types in the folder do not count). The
    flag is about this book needing a yes before it moves out,
    not a plan to do anything to the folder. A folder down to
    one book says so plainly."""
    if live_count <= 1:
        return ("Folder holds 1 audiobook (.m4b) — the others have "
                "moved out since the scan")
    others = live_count - 1
    return (f"Shares a folder with {others} other "
            f"audiobook{'s' if others != 1 else ''} (.m4b) — "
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
    """Recount the .m4b files in each actionable problem's folder
    RIGHT NOW and rewrite the multi-file count in its served
    reason (cached by folder — many problems share one). The
    persisted scan record is never touched: callers refresh the
    copy served from the status endpoint, so the scan-time truth
    stays on disk and the card shows today's count. A folder
    that no longer holds the file (or any .m4b) keeps its
    scan-time reason — approve re-validates the file anyway."""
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
            cache[folder] = _count_m4b(folder)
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


def scan_book(path: str, output_dir: str, lookup_fn=None,
              folder_m4b_count: int = 1,
              categories: list[str] | None = None) -> dict:
    """The batch-update proposal for one .m4b.

    Returns {"path", "rel_path", "filename", "author", "title",
    "current_title", "new_title" | None, "current_folder",
    "new_folder" | None, "destination" | None, "series",
    "series_position", "series_source", "changes": [...],
    "raw_author", "current_artist_sort", "new_artist" | None,
    "new_artist_sort" | None, "current_album_sort",
    "new_album_sort" | None, "current_album", "new_album" | None,
    "current_genre", "new_genre" |
    None, "folder_file_count", "flag_reason", "needs_approval"}.
    "changes" is empty when the book is already fine; "flag_reason"
    is "" for a small fix that may auto-apply, and the reason it
    needs approval otherwise. An unreadable file returns
    {"path", "skipped": reason} instead. Nothing is written,
    moved or retagged here.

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
    try:
        info = build_mod.probe(path)
    except Exception as exc:
        return {"path": path, "skipped": f"Unreadable: {exc}"}
    tags = _tags(path)
    filename = os.path.basename(path)
    stem = os.path.splitext(filename)[0]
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
            destination = os.path.join(expected_folder, filename)
            changes.append("move")

    # Approval gates. A folder holding several audiobooks is never
    # fixed blind — the books in it need eyes on them first. A
    # move onto an existing file would overwrite it, and a move
    # into a folder that already holds another audiobook would
    # leave two books in one folder — both wait for approval too.
    reasons: list[str] = []
    if changes and folder_m4b_count > 1:
        reasons.append(_folder_reason(folder_m4b_count))
    if destination is not None and os.path.exists(destination):
        reasons.append("Already in Plex")
    elif destination is not None and _count_m4b(
            os.path.dirname(destination)) > 0:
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
        "folder_file_count": folder_m4b_count,
        "flag_reason": " · ".join(reasons),
        "needs_approval": bool(reasons),
    }


def scan_output_dir(output_dir: str, lookup_fn=None,
                    categories: list[str] | None = None,
                    progress_fn=None) -> dict:
    """Walk the completed folder for .m4b files and propose fixes.

    Returns {"scanned", "proposals" (books with changes, sorted
    by author/title), "already_fine", "skipped" (unreadable files
    with reasons), "books" (every readable book's series/author
    record, for the author-split flag and the per-series list)}.
    Read-only — no file is touched. Dot-files (AppleDouble "._"
    clutter) are ignored, not scanned. progress_fn(done, total,
    stage), when given, is called after each book is scanned
    (stage "scanning") so a caller can show live progress.
    """
    found: list[str] = []
    for root, dirs, files in os.walk(output_dir):
        dirs.sort()
        for name in sorted(files):
            if name.startswith("."):
                continue
            if os.path.splitext(name)[1].lower() != ".m4b":
                continue
            found.append(os.path.join(root, name))
    counts: dict[str, int] = {}
    for path in found:
        folder = os.path.dirname(path)
        counts[folder] = counts.get(folder, 0) + 1
    proposals: list[dict] = []
    skipped: list[dict] = []
    books: list[dict] = []
    for i, path in enumerate(found):
        result = scan_book(path, output_dir, lookup_fn,
                           folder_m4b_count=counts[os.path.dirname(path)],
                           categories=categories)
        if result.get("skipped"):
            skipped.append({
                "path": path,
                "rel_path": os.path.relpath(path, output_dir),
                "filename": os.path.basename(path),
                "reason": result["skipped"]})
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
            if result["changes"]:
                proposals.append(result)
        if progress_fn is not None:
            progress_fn(i + 1, len(found), "scanning")
    proposals.sort(key=lambda p: (p["author"].lower(),
                                  p["title"].lower()))
    scanned = len(found)
    return {"scanned": scanned, "proposals": proposals,
            "already_fine": scanned - len(proposals) - len(skipped),
            "skipped": skipped, "books": books}


def apply_row(row: dict, output_dir: str, temp_dir: str,
              log=None, allow_overwrite: bool = False) -> dict:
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
    deletes folders — an emptied old folder stays in place.

    Returns {"path", "ok": True, "applied": [...],
    "destination": final_path} or {"path", "ok": False,
    "reason": ...}.
    """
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
                       or new_album_sort is not None)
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
    if not kinds:
        return None
    return kinds


def problem_reason_kinds(reason: str) -> list[str]:
    """The reason kinds inside a needs-approval problem's reason
    string (several can be joined with " · "): "multi_file_folder"
    ("Shares a folder with N other audiobooks (.m4b)" — or the
    older "Folder holds N audiobooks", still matched for states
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
             progress_fn=None, counts_fn=None) -> dict:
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
    proposals that will actually be auto-fixed (needs_approval
    proposals are flagged, never fixed, so they are not in it);
    fix_remaining is fix_total minus the fixable proposals
    processed so far (applied OK or failed — a failed apply
    becomes a problem, but the file is no longer left to fix in
    this pass), so it counts down to 0 as the applying stage
    proceeds. The return also carries "fix_total".
    """
    collected = scan_output_dir(output_dir, lookup_fn,
                                categories=categories,
                                progress_fn=progress_fn)
    applied: list[dict] = []
    problems: list[dict] = []
    # Proposals that will actually be auto-fixed: the
    # needs_approval ones are flagged, never fixed.
    fix_total = sum(1 for p in collected["proposals"]
                    if not p["needs_approval"])
    fix_done = 0
    for item in collected["skipped"]:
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
        result = apply_row(proposal, output_dir, temp_dir, log=log)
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
