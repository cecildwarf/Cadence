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
  * a metadata lookup (ASIN first, else title/author search) that
    tries to fill the gaps. The narrator is best-effort, never a
    blocker — and when several editions exist, the one whose
    runtime matches the file wins (metadata.pick_best_edition),
    so a re-recorded book gets the right narrator, not just the
    first search hit. If no edition matches, the lookup is
    dropped and the file moves on without it.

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


def read_embedded(path: str) -> dict:
    """Embedded tags of one audio file, via mutagen. Never raises.

    Conventions (Audible m4b and ordinary mp3 agree on these):
    title <- title/©nam, author <- album-artist/aART (falling back
    to artist/©ART when that is the only name present), narrator <-
    artist/©ART when it differs from the author. Cover is any
    embedded picture (covr/APIC/FLAC picture).
    """
    out = {"title": "", "author": "", "narrator": "", "genre": "",
           "year": "", "description": "", "has_cover": False}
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


def _lookup_for(title: str, author: str, asin: str,
                duration: float, api_url: str) -> dict | None:
    """Best-effort metadata lookup. ASIN first (exact edition),
    else the edition whose runtime matches the file. Returns the
    normalised record, or None when nothing comes back — the
    caller moves on without it, never blocks on it."""
    try:
        if asin:
            return meta_mod.fetch_by_asin(asin, api_url)
        if title:
            return meta_mod.search_best(title, author, duration,
                                        file_count=1,
                                        api_url=api_url)
    except Exception:
        return None
    return None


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

    lookup = _lookup_for(title or guess.get("title", ""), author,
                         asin, duration, audnexus_url or meta_mod.DEFAULT_API_URL)
    lookup_runtime = None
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
            lookup_runtime = None
    if lookup:
        if not title:
            title = lookup.get("title") or ""
            title_source = "audnexus"
        if not author:
            author = lookup.get("author") or ""
            author_source = "audnexus"
    if not title:
        title = guess.get("title") or os.path.splitext(base)[0]
        title_source = "filename-guess"
    if not author:
        author = guess.get("author") or ""
        author_source = "filename-guess"

    metadata = {"title": title, "author": author,
                "narrator": embedded["narrator"] or "",
                "genre": embedded["genre"] or "",
                "year": embedded["year"] or "",
                "description": embedded["description"] or "",
                "asin": asin,
                "source": "filename-guess"}
    if lookup:
        # Lookup fills the fields the file does not carry itself —
        # narrator, series, cover, chapters, runtime. The file's own
        # title/author win where it has them (they are what Plex
        # reads out of the file); the build-time lookup in _run_build
        # already overwrites them for the queue path, where the
        # finished file's tags are written fresh.
        for key in ("series", "series_position",
                    "genre", "year", "description", "cover_url",
                    "chapters", "runtime_seconds", "runtime_minutes"):
            if lookup.get(key) and not metadata.get(key):
                metadata[key] = lookup[key]
        if lookup.get("narrator"):
            metadata["narrator"] = lookup["narrator"]
        metadata["asin"] = lookup.get("asin") or asin
        metadata["source"] = "audnexus"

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
