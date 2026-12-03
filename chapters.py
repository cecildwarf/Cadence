"""
Cadence — bulk chapter-title rename planning.

A job's ``chapter_title`` has exactly one use: it becomes the
title of that file's [CHAPTER] marker in the finished .m4b
(see build.py ``write_ffmetadata``), which is what Plex shows
as the chapter list. It plays no part in sorting — sorting uses
disc/track numbers and the confirmed file order. Left alone, a
chapter title defaults to the filename stem ("Fyre D01 T01"),
so a CD-rip book shows 200-odd disc/track labels in Plex.

``plan_rename`` computes the new titles without touching
anything, so the UI can show the full list for the user to
verify (files must be in the right order first — a rename
trusts the current order) and only then apply it.

Modes:
  "numbered" — "Chapter 1", "Chapter 2", ... plain numbers, no
      padding. Always available. This is also the default title
      a file gets when a job is created (see app.py).
  "metadata" — real chapter titles from the audnexus chapter
      list, mapped by time: each file gets the title of the book
      chapter it starts in (cumulative file durations vs the
      chapters' start/length). Several files usually fall inside
      one book chapter, so the 2nd, 3rd... file in a chapter gets
      " · Part 2", " · Part 3" after the title. Requires a usable
      chapter list (titles plus start/length); Fyre's record, for
      example, carries no chapters at all, so that book can only
      be numbered. Raises ValueError when the list is unusable.

Pure functions — no I/O — so they are easy to unit-test.
"""

from __future__ import annotations


def numbered_title(index: int, total: int) -> str:
    """'Chapter 1', 'Chapter 2', ... — plain numbers, no padding.
    Plex lists chapters in time order, so padding buys nothing,
    and 'Chapter 001' reads worse than 'Chapter 1'."""
    return f"Chapter {index}"


def usable_chapters(chapters: list[dict]) -> list[dict]:
    """Chapters with a title and a usable start/length, in order.
    The shared 'is this chapter list real?' test — used by the
    rename planner and by the build/direct-place chapter choice."""
    usable = []
    for ch in chapters or []:
        if not isinstance(ch, dict):
            continue
        title = (ch.get("title") or "").strip()
        start = float(ch.get("start_sec") or 0)
        length = float(ch.get("length_sec") or 0)
        if title and length > 0:
            usable.append({"title": title, "start": start, "length": length})
    usable.sort(key=lambda c: c["start"])
    return usable


def plan_rename(files: list[dict], chapters: list[dict],
                mode: str) -> tuple[list[dict], list[str]]:
    """Plan new chapter titles for ``files`` in their current order.

    Returns (planned, warnings); planned is one entry per file:
    {"index": 1-based, "file": name, "old": current title,
     "new": planned title}. Raises ValueError for "metadata" mode
    when there is no usable chapter list.
    """
    if mode not in ("numbered", "metadata"):
        raise ValueError(f"Unknown rename mode '{mode}'")
    if not files:
        raise ValueError("No files to rename")
    total = len(files)
    warnings: list[str] = []
    planned: list[dict] = []

    usable = usable_chapters(chapters) if mode == "metadata" else []
    if mode == "metadata" and not usable:
        raise ValueError(
            "No chapter list in the metadata for this book "
            "(audnexus returns no chapters for it) — use the "
            "numbered rename (Chapter 01, Chapter 02, ...) instead.")

    # Cumulative start time of each file, in current order.
    starts: list[float] = []
    cursor = 0.0
    for f in files:
        starts.append(cursor)
        cursor += float(f.get("duration") or 0)

    seen_in_chapter: dict[str, int] = {}
    for i, f in enumerate(files):
        old = f.get("chapter_title") or ""
        if mode == "numbered":
            new = numbered_title(i + 1, total)
        else:
            start = starts[i]
            # The book chapter this file starts in: the last one
            # whose start is at or before the file's start; a file
            # before the first chapter's start takes that chapter,
            # and one past the last chapter's end keeps it.
            chosen = usable[0]
            for ch in usable:
                if ch["start"] <= start:
                    chosen = ch
                else:
                    break
            title = chosen["title"]
            seen_in_chapter[title] = seen_in_chapter.get(title, 0) + 1
            n = seen_in_chapter[title]
            new = title if n == 1 else f"{title} · Part {n}"
            if not old:
                warnings.append(
                    f"#{i + 1} {f.get('name', '')}: no chapter title yet — "
                    f"setting '{new}'.")
        planned.append({
            "index": i + 1,
            "file": f.get("name") or "",
            "old": old,
            "new": new,
        })
    if mode == "metadata" and len(usable) < total:
        warnings.append(
            f"{len(usable)} book chapter(s) cover {total} file(s) — "
            f"files inside one chapter share its title "
            f"(marked Part 2, Part 3, ...).")
    return planned, warnings
