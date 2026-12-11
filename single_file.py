"""
Cadence — single-file intake validation + chapter choice.

A lone audio file used to go straight to the queue with nothing
but a filename guess behind it: no check that its tags, cover or
chapters were any good, and a single .m4b came out of the build
as one giant "Chapter 1". Now every single file is validated
before it is queued:

  * probe (duration/codec) — a file ffprobe cannot read is an issue.
  * embedded tags (title/author/narrator) + cover (embedded, or a
    cover.jpg/folder.jpg next to the file) + embedded chapters.
  * a metadata lookup — the same chain as the interactive Look
    up (Audible ID from the filename, then title/author search,
    then Apple Books) — that tries to fill the gaps. The narrator
    is best-effort, never a blocker — and when several editions
    exist, the one whose runtime matches the file wins
    (metadata.pick_best_edition), so a re-recorded book gets the
    right narrator, not just the first search hit. If no edition
    matches, the lookup is dropped and the file moves on without
    it. A record that disagrees with the file's own tags (author,
    series, or a radically different title) is likewise not
    applied: the disagreement is named as an issue for manual
    review instead of silently stamping a similar-title match's
    series/narrator/cover/chapters on the file.

Routes (see validate_single_file):
  * "direct" — already .m4b, with its own title + author + cover:
    the file is placed in its Plex folder as-is, no ffmpeg pass.
  * "auto_queue" — title + author confirmed (tags or a matching
    lookup), only needs converting: straight to the queue. (The
    name matches what the API returns for a queued job — the
    folder and single-file intake paths both enqueue on it.)
  * "review" — metadata missing or only a filename guess, probe
    failure, or the lookup runtime disagrees with the file: to
    Current book, where the gaps can be fixed before it queues.

Chapters: the file's own embedded chapters always win — they are
never replaced. Only when a file has no embedded chapters at all
is the book's real list fetched and added automatically, when it
fits the file — never flattened to one "Chapter 1" (see
choose_build_chapters / chapter_update).
"""
from __future__ import annotations

import os

import build as build_mod
import chapters as chapters_mod
import metadata as meta_mod
import cadence_queue as queue_mod

COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png",
               "folder.jpg", "folder.jpeg", "folder.png")

# A lookup whose runtime is this far from the file is the wrong
# edition (or the wrong book) — do not trust its narrator/chapters.
RUNTIME_MISMATCH_MAX = 0.25

# Confidence comparison thresholds (lookup record vs the file's
# own evidence). Embedded tags are strong evidence: a title that
# scores below this against the found record is a different book
# until a human says otherwise. A filename guess is weaker —
# Audible names truncate titles ("100 Poems Every Chil_...") — so
# it only blocks when it flatly disagrees.
EMBEDDED_TITLE_MIN_SCORE = 0.80
GUESS_TITLE_MIN_SCORE = 0.55


def read_embedded(path: str) -> dict:
    """Embedded tags of one audio file, via mutagen. Never raises.

    Conventions (Audible m4b and ordinary mp3 agree on these):
    title <- title/©nam, author <- album-artist/aART (falling back
    to artist/©ART when that is the only name present), narrator <-
    artist/©ART when it differs from the author, series <-
    SERIES/SERIES-PART atoms or a grouping tag ("Series, Book N").
    Cover is any embedded picture (covr/APIC/FLAC picture).
    """
    out = {"title": "", "author": "", "narrator": "", "genre": "",
           "year": "", "description": "", "series": "",
           "series_position": "", "has_cover": False}
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(path)
        if audio is None:
            return out
        easy = None
        try:
            easy = MutagenFile(path, easy=True)
        except Exception:
            easy = None

        def _easy(key: str) -> str:
            if easy is None:
                return ""
            vals = easy.get(key) or []
            return str(vals[0]).strip() if vals else ""

        title = _easy("title")
        albumartist = _easy("albumartist")
        artist = _easy("artist")
        out["title"] = title
        out["author"] = albumartist or artist
        if albumartist and artist and artist != albumartist:
            out["narrator"] = artist
        out["genre"] = _easy("genre")
        date = _easy("date")
        out["year"] = date[:4] if date else ""

        tags = getattr(audio, "tags", None)
        if tags is not None:
            try:
                keys = list(tags.keys())
            except Exception:
                keys = []
            # Raw per-format extras easy tags do not expose.
            if any(str(k).lower().startswith("apic") for k in keys):
                out["has_cover"] = True
            if "covr" in keys:
                out["has_cover"] = True
            if not out["title"]:
                for key in ("\xa9nam", "TIT2"):
                    if key in keys and tags[key]:
                        out["title"] = str(tags[key][0]).strip()
                        break
            if not out["description"]:
                for key in ("desc", "ldes"):
                    if key in keys and tags[key]:
                        out["description"] = str(tags[key][0]).strip()
                        break
                for key in keys:
                    if str(key).upper().startswith("COMM"):
                        try:
                            out["description"] = str(tags[key]).strip()
                        except Exception:
                            pass
                        break
            # Series evidence: Audible-style SERIES / SERIES-PART
            # atoms (MP4 freeform, ID3 TXXX, Vorbis comments), else
            # a grouping tag in "Series, Book N" shape.
            def _raw_text(value) -> str:
                if isinstance(value, (list, tuple)):
                    value = value[0] if value else ""
                if isinstance(value, bytes):
                    return value.decode("utf-8", "ignore").strip()
                # ID3 text frames stringify to their text.
                text = getattr(value, "text", None)
                if isinstance(text, (list, tuple)) and text:
                    return str(text[0]).strip()
                return str(value or "").strip()

            grouping = ""
            for key in keys:
                lowered = str(key).lower()
                if lowered == "series" or lowered.endswith(":series"):
                    out["series"] = out["series"] or _raw_text(tags[key])
                elif lowered in ("series-part", "series_part") or \
                        lowered.endswith((":series-part",
                                          ":series_part")):
                    out["series_position"] = \
                        out["series_position"] or _raw_text(tags[key])
                elif lowered in ("©grp", "tit1", "grouping",
                                 "contentgroup"):
                    grouping = grouping or _raw_text(tags[key])
            grouping = grouping or _easy("grouping")
            if grouping and (not out["series"]
                             or not out["series_position"]):
                name, position = meta_mod.parse_series_value(grouping)
                out["series"] = out["series"] or name
                out["series_position"] = \
                    out["series_position"] or position
        pictures = getattr(audio, "pictures", None)
        if pictures:
            out["has_cover"] = True
    except Exception:
        # A tag read must never kill a scan — return what we got.
        pass
    return out


def find_sibling_cover(path: str) -> str | None:
    """cover.jpg / folder.jpg (etc.) sitting next to the file."""
    folder = os.path.dirname(path)
    try:
        names = {n.lower(): n for n in os.listdir(folder)}
    except OSError:
        return None
    for want in COVER_NAMES:
        if want in names:
            return os.path.join(folder, names[want])
    return None


def _is_no_match(exc: Exception) -> bool:
    """A positive 'not in the catalog' answer, as opposed to the
    catalog being unreachable. Only a no-match may fall through
    to the next lookup rung."""
    if isinstance(exc, meta_mod.AudnexusNoMatchError):
        return True
    return isinstance(exc, ValueError) and \
        "no edition" in str(exc)


def _lookup_for(title: str, author: str, asin: str,
                duration: float, api_url: str) -> dict | None:
    """Best-effort metadata lookup for a file about to queue.

    The same chain the interactive Look up runs, so a book that
    jumps straight to the queue gets the same searches: Audible
    ID first (exact edition), then audnexus title search (the
    edition whose runtime matches the file), then Apple Books
    (audiobook, then ebook) — each rung only on the previous
    rung's no-match. An ASIN fetch that fails falls through to
    title search rather than giving up. Returns the normalised
    record, or None when nothing comes back — the caller routes
    to review on missing fields, never blocks on the lookup.
    """
    if asin:
        try:
            return meta_mod.fetch_by_asin(asin, api_url)
        except Exception:
            pass  # fall through: the title may still match
    if not title:
        return None
    try:
        return meta_mod.search_best(title, author, duration,
                                    file_count=1,
                                    api_url=api_url)
    except Exception as exc:
        if not _is_no_match(exc):
            return None
    try:
        return meta_mod.search_apple_books(title, author, duration)
    except Exception:
        return None


def _position_text(value) -> str:
    text = str(value or "").strip().lower()
    try:
        number = float(text)
    except ValueError:
        return text
    return str(int(number)) if number == int(number) else str(number)


def _confidence_issues(lookup: dict, embedded: dict,
                       guess: dict) -> list[str]:
    """Compare a lookup record against the file's own evidence.

    A similar-title match can be the wrong book. When the file's
    tags (strong evidence) or filename guess (weaker) flatly
    disagree with what the search found — author, series, or a
    radically different title — the book goes to manual review
    with the disagreement named, instead of silently stamping
    the found record's series/narrator/cover/chapters on it.
    Agreement, absence, and packaging-only differences (series
    prefixes, subtitles) pass without friction. An ASIN-exact
    match goes through the same check: the ID came from the
    file's own name, but a mislabeled file's tags contradicting
    it are still worth a human's eyes.
    """
    issues: list[str] = []
    found_title = (lookup.get("title") or "").strip()
    # Every author the search returned, not just the first: any
    # overlap with the file's authors is agreement, and the kept
    # author is the match alone (see validate_single_file).
    found_authors = meta_mod.record_author_names(lookup)
    found_author = ", ".join(found_authors)
    found = f"'{found_title}'" + (f" by {found_author}"
                                   if found_author else "")

    embedded_title = (embedded.get("title") or "").strip()
    guess_title = (guess.get("title") or "").strip()
    title_score = None
    if found_title and embedded_title:
        title_score = meta_mod.title_match_score(embedded_title,
                                                 found_title)
        if title_score < EMBEDDED_TITLE_MIN_SCORE:
            issues.append(
                f"Search found {found}, but the file's tags say "
                f"title '{embedded_title}' — check it's the right "
                f"book before queueing.")
    elif found_title and guess_title:
        title_score = meta_mod.title_match_score(guess_title,
                                                 found_title)
        meaningful = guess_title.lower() not in (
            "book", "audiobook", "unknown", "untitled") and (
            len(guess_title.split()) >= 2 or len(guess_title) >= 5)
        if meaningful and title_score < GUESS_TITLE_MIN_SCORE:
            issues.append(
                f"Search found {found}, but the filename says "
                f"'{guess_title}' — check it's the right book "
                f"before queueing.")

    embedded_author = (embedded.get("author") or "").strip()
    guess_author = (guess.get("author") or "").strip()
    # Any overlap agrees: tags naming two authors match a search
    # returning one of them (and vice versa). No overlap at all
    # is still a disagreement worth a human's eyes.
    if embedded_author and found_authors and \
            meta_mod.matching_author(embedded_author,
                                     found_authors) is None:
        issues.append(
            f"Search found {found}, but the file's tags say "
            f"author '{embedded_author}' — check it's the right "
            f"book before queueing.")
    elif guess_author and found_authors and \
            meta_mod.matching_author(guess_author,
                                     found_authors) is None and \
            (title_score is None or title_score < 0.98):
        issues.append(
            f"Search found {found}, but the filename says author "
            f"'{guess_author}' — check it's the right book before "
            f"queueing.")

    embedded_series = (embedded.get("series") or "").strip()
    found_series = (lookup.get("series") or "").strip()
    if embedded_series and found_series and \
            not meta_mod.series_names_agree(embedded_series,
                                            found_series):
        issues.append(
            f"Search found {found} in series '{found_series}', "
            f"but the file's tags say series '{embedded_series}' "
            f"— check it's the right book before queueing.")
    else:
        embedded_pos = _position_text(embedded.get("series_position"))
        found_pos = _position_text(lookup.get("series_position"))
        if embedded_pos and found_pos and embedded_pos != found_pos:
            series_name = found_series or embedded_series
            issues.append(
                f"Search found {found} as "
                f"{series_name + ' ' if series_name else ''}book "
                f"{found_pos}, but the file's tags say book "
                f"{embedded_pos} — check it's the right book "
                f"before queueing.")
    return issues


def validate_single_file(path: str, audnexus_url: str = "") -> dict:
    """Validate one audio file and decide where it goes.

    Returns {"route", "issues", "metadata", "metadata_source",
    "embedded", "embedded_chapters", "cover_source", "duration",
    "codec"} where route is "direct" | "auto_queue" | "review".
    """
    base = os.path.basename(path)
    ext = os.path.splitext(path)[1].lower()
    issues: list[str] = []

    embedded = read_embedded(path)
    try:
        info = build_mod.probe(path)
        duration = float(info["duration"])
    except build_mod.BuildError as exc:
        return {"route": "review",
                "issues": [f"Could not read this file: {exc}"],
                "metadata": {"title": os.path.splitext(base)[0]},
                "metadata_source": "filename-guess",
                "embedded": embedded, "embedded_chapters": [],
                "cover_source": "none", "duration": 0, "codec": "unknown"}
    embedded_chapters = build_mod.probe_chapters(path)
    sibling_cover = find_sibling_cover(path)

    guess = queue_mod.guess_metadata_from_name(base)
    asin = (guess.get("asin") or "").strip()
    title = embedded["title"] or ""
    author = embedded["author"] or ""
    title_source = "embedded" if embedded["title"] else ""
    author_source = "embedded" if embedded["author"] else ""

    # A book that jumps straight to the queue gets the same
    # metadata searches as the interactive Look up: Audible ID,
    # then title search, then Apple Books (see _lookup_for).
    lookup = _lookup_for(title or guess.get("title", ""),
                         author or guess.get("author", ""),
                         asin, duration,
                         audnexus_url or meta_mod.DEFAULT_API_URL)
    # "accepted" — the record below was checked against the file
    # and may fill its gaps. "rejected" — a record came back but
    # disagreed with the file (runtime or confidence); it is not
    # applied, and the build-time stage must not resurrect it.
    # "none" — no record came back at all.
    lookup_status = "none"
    if lookup:
        lookup_runtime = lookup.get("runtime_seconds") or None
        if lookup_runtime and abs(lookup_runtime - duration) / max(duration, 1) > RUNTIME_MISMATCH_MAX:
            # The ASIN/search matched the wrong edition — do not
            # trust its narrator or chapters.
            issues.append(
                f"Metadata match runs "
                f"{lookup_runtime / 60:.0f} min but this file is "
                f"{duration / 60:.0f} min — probably the wrong edition.")
            lookup = None
            lookup_status = "rejected"
    if lookup:
        conflicts = _confidence_issues(lookup, embedded, guess)
        if conflicts:
            # The search found something, but the file's own tags
            # say otherwise. Keep the embedded fields, name the
            # disagreement, and let a human decide in Current
            # book — Look up there pulls the found record in if
            # it is right after all.
            issues.extend(conflicts)
            lookup = None
            lookup_status = "rejected"
        else:
            lookup_status = "accepted"
    lookup_source = (lookup or {}).get("source") or "audnexus"
    if lookup:
        if not title:
            title = lookup.get("title") or ""
            title_source = lookup_source
        # Exactly one author survives an accepted lookup (Plex
        # groups a multi-author string as its own author): the
        # returned author matching the file's tag/guess, extras
        # on both sides discarded; with no existing author, the
        # first returned. Catalog spelling of the match is kept.
        returned_authors = meta_mod.record_author_names(lookup)
        kept_author = meta_mod.choose_single_author(
            embedded["author"] or guess.get("author", ""),
            returned_authors)
        if kept_author:
            if author and kept_author.lower() == author.lower():
                author = kept_author
            else:
                # New author, a discarded co-author, or catalog
                # spelling replacing the tag's: the finished file
                # must be built to stamp the single kept name, so
                # this is no longer a direct-place candidate.
                author = kept_author
                author_source = lookup_source
    if not title:
        title = guess.get("title") or os.path.splitext(base)[0]
        title_source = "filename-guess"
    if not author:
        author = guess.get("author") or ""
        author_source = "filename-guess"

    metadata = {"title": title, "author": author,
                "authors": author,
                "author_list": meta_mod.split_author_names(author),
                "narrator": embedded["narrator"] or "",
                "series": embedded.get("series") or "",
                "series_position": embedded.get("series_position") or "",
                "genre": embedded["genre"] or "",
                "year": embedded["year"] or "",
                "description": embedded["description"] or "",
                "asin": asin,
                "lookup_status": lookup_status,
                "source": "embedded"
                if title_source == author_source == "embedded"
                else "filename-guess"}
    if lookup:
        # An accepted lookup fills the fields the file does not
        # carry itself — narrator, series, cover, chapters,
        # runtime. The file's own title/series win where it has
        # them (they are what Plex reads out of the file, and the
        # confidence check above has verified the found record
        # agrees with them); the author is the single kept name
        # chosen above.
        for key in ("series", "series_position",
                    "genre", "year", "description", "cover_url",
                    "chapters", "runtime_seconds", "runtime_minutes"):
            if lookup.get(key) and not metadata.get(key):
                metadata[key] = lookup[key]
        if lookup.get("narrator"):
            metadata["narrator"] = lookup["narrator"]
        metadata["asin"] = lookup.get("asin") or asin
        metadata["source"] = lookup_source
        if lookup.get("source_label"):
            metadata["source_label"] = lookup["source_label"]

    if embedded["has_cover"]:
        cover_source = "embedded"
    elif sibling_cover:
        cover_source = "sibling"
    elif metadata.get("cover_url"):
        cover_source = "lookup"
    else:
        cover_source = "none"

    # The route: strong title/author (tags, or a lookup that
    # matched the file's length) is what queues; a filename guess
    # alone is missing metadata.
    if title_source == "filename-guess":
        issues.append("No title in the file's tags — look it up or type it in.")
    if author_source == "filename-guess":
        issues.append("No author in the file's tags — look it up or type it in.")
    if not issues and ext == ".m4b" and cover_source != "none" \
            and title_source == "embedded" and author_source == "embedded":
        # Direct: the file itself already carries its title, author
        # and cover — moving it as-is cannot strand Plex with blank
        # tags. A lookup-only title/author still goes through the
        # build, which writes those tags into the finished file.
        route = "direct"
    elif not issues:
        route = "auto_queue"
    else:
        route = "review"
    return {"route": route, "issues": issues, "metadata": metadata,
            "metadata_source": metadata["source"],
            "embedded": embedded,
            "embedded_chapters": embedded_chapters,
            "cover_source": cover_source, "duration": duration,
            "codec": info["codec"]}


def choose_build_chapters(meta_chapters, embedded_chapters,
                          file_duration: float) -> list[dict] | None:
    """The chapter list a single-file build should write: the
    file's own embedded chapters whenever it has any — they are
    never replaced by the metadata list. Only when the file has
    no embedded chapters at all is the book's real list tried,
    when it fits the file; else None (caller falls back to the
    per-file 'Chapter 1')."""
    if embedded_chapters:
        return embedded_chapters
    usable = chapters_mod.usable_chapters(meta_chapters)
    if usable:
        total = sum(c["length"] for c in usable)
        if total > 0 and abs(total - file_duration) / max(file_duration, 1) <= 0.10:
            return [{"title": c["title"], "start_sec": c["start"],
                     "length_sec": c["length"]} for c in usable]
    return None


def chapters_match(a, b, start_tolerance: float = 5.0) -> bool:
    """Do two chapter lists describe the same chapters (same count,
    same titles, starts within a few seconds)?"""
    if not a or not b or len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if ((x.get("title") or "").strip().lower()
                != (y.get("title") or "").strip().lower()):
            return False
        if abs(float(x.get("start_sec") or 0)
               - float(y.get("start_sec") or 0)) > start_tolerance:
            return False
    return True


def chapter_update(meta_chapters, embedded_chapters,
                   file_duration: float) -> list[dict] | None:
    """For a direct-place file: the chapters it should end up with,
    or None when what it already has is right (no rewrite needed)
    or there is nothing better to write."""
    chosen = choose_build_chapters(meta_chapters, embedded_chapters,
                                   file_duration)
    if chosen is None:
        return None
    if embedded_chapters and chapters_match(chosen, embedded_chapters):
        return None
    return chosen
