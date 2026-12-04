"""
Cadence — metadata lookup via audnexus (public, no API key).

Public API: https://api.audnex.us — no account, no API key, no
auth header on any endpoint Cadence uses. (The old host
``api.audnexus.com`` is dead — it returns empty replies — and the
old ``/books?title=`` search route 404s on the current API, so
both were wrong here until 2026-12-02. The project now points
new users at its successor AudiobookDB, but audnexus "remains
online and maintained" per its README.)

Primary source: https://api.audnex.us/books/<ASIN>
  e.g. https://api.audnex.us/books/B00BW9HUF6 (Fyre)
Returns title, authors, narrators, description, series name /
position, genres, release year, cover URL (image), runtime
(``runtimeLengthMin``), ASIN, etc.
Two fields need a second look, because the obvious place is
empty for real books:
* Series: the book record's ``series`` list is null for Fyre
  (and Flyte), but ``seriesPrimary`` carries it —
  {"name": "Septimus Heap", "position": "7"} — so normalise
  reads that when ``series`` is empty.
* Chapters: the book record carries no chapter list at all.
  They live on ``GET /books/<ASIN>/chapters`` — 54 chapters
  for Fyre, with real titles ("Prologue: Harbinger",
  "1: What Lies Beneath", ...) and start offsets, no auth
  needed. fetch/search call it when the book has no chapters.
  (The bare ``/chapters/<ASIN>`` route 404s — it is not a
  public route.)

Fallback search: ``GET /books/search?q=<title> <author>`` and
take the first match (verified live 2026-12-02: ``q=Fyre Angie
Sage`` returns exactly the Fyre record). If both fail, the
caller proceeds with manual fields — the lookup is never allowed
to block a build. Diagnostic logging: every request goes through
``_audnexus_get``, which logs the exact request (method, full URL
with the query string as sent, params dict, headers) before
sending, and on a non-200 logs the status code, content-type and
response body, or on a transport failure the exception type and
message. The public functions take an optional ``log`` callable
(``log(level, message)``); app.py passes the job log so the
request and the error sit right before the caller's "lookup
failed" line. No secret is sent to audnexus (no key, no auth
header), so none can leak into those lines.

The chapters endpoint (``/chapters/<ASIN>``) is NOT used: on a
self-hosted audnexus it needs registered Audible device
credentials (ADP_TOKEN / PRIVATE_KEY), which Cadence has no
business holding. The book endpoint's embedded chapters, when
present, are all we need for the health check's runtime.

audnexus field mapping (as returned by the API):
  title, authors: [{name}], narrators: [{name}],
  series: [{name, position}] (or null), genres: [{name}],
  releaseDate / publicationDate, description, image, chapters,
  runtimeLengthMin / runtimeLengthSec.
"""

from __future__ import annotations

import re
import requests

DEFAULT_API_URL = "https://api.audnex.us"
TIMEOUT = 15

_ASIN_RE = re.compile(r"(?<![A-Z0-9])(B0[A-Z0-9]{8})(?![A-Z0-9])", re.IGNORECASE)


def extract_asin(text: str) -> str | None:
    """Pull a bare ASIN (B0...) out of pasted text / a URL / a filename."""
    if not text:
        return None
    m = _ASIN_RE.search(text)
    return m.group(1).upper() if m else None


def _first_name(items) -> str:
    if not items:
        return ""
    first = items[0]
    return first.get("name", "") if isinstance(first, dict) else str(first)


def _all_names(items) -> str:
    if not items:
        return ""
    names = []
    for it in items:
        names.append(it.get("name", "") if isinstance(it, dict) else str(it))
    return ", ".join(n for n in names if n)


def _runtime_seconds(book: dict) -> float | None:
    """Expected total runtime in seconds, from whatever audnexus
    field carries it. The book endpoint reports ``runtimeLengthMin``
    (minutes); the chapters endpoint reports ``runtimeLengthMs`` /
    ``runtimeLengthSec``. A bare ``length`` is ambiguous (minutes
    on the book endpoint): values up to 3000 are read as minutes,
    larger ones as seconds — a real audiobook is never 3000
    seconds (50 min) short of... in practice runtimes are 1–30 h,
    so the split is safe. Returns None when nothing usable exists.
    """
    for key, unit in (("runtime_seconds", "s"), ("runtimeLengthSec", "s"),
                      ("duration_seconds", "s"), ("runtimeLengthMs", "ms"),
                      ("runtimeLengthMin", "min"), ("runtime_minutes", "min"),
                      ("runtimeLengthMinutes", "min"), ("lengthMin", "min"),
                      ("lengthMinutes", "min")):
        val = book.get(key)
        if val is None:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        if num <= 0:
            continue
        if unit == "ms":
            return num / 1000.0
        if unit == "min":
            return num * 60.0
        return num
    val = book.get("length")
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    # Bare `length`: minutes when it looks like minutes (<= 3000),
    # seconds when it is clearly a second count.
    return num * 60.0 if num <= 3000 else num


def _chapter_seconds(ch: dict) -> tuple[float, float]:
    """(start_sec, length_sec) for one audnexus chapter entry.

    The book endpoint uses ``startTimeMs``/``lengthMs``; the
    chapters endpoint uses ``startOffsetMs``/``startOffsetSec``/
    ``lengthMs``. Millisecond values are > 100000 for any real
    start/length past ~100 s, so anything above that is ms.
    """
    def _secs(*keys):
        for key in keys:
            val = ch.get(key)
            if val is None:
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if num < 0:
                continue
            if key.lower().endswith("ms"):
                return num / 1000.0
            if num > 100000:
                return num / 1000.0
            return num
        return 0.0

    start = _secs("startOffsetSec", "startOffsetMs", "startTimeMs",
                  "startTimeSec", "start")
    length = _secs("lengthMs", "lengthSec", "length")
    return start, length


def _audnexus_get(log, url, params=None, *, error_level="ERROR"):
    """One audnexus GET with diagnostic logging.

    Logs the exact request before sending — method, the full URL
    with the query string as requests will send it (params rendered
    in, e.g. ``GET .../books/search?q=Flyte``), the params dict and
    the headers — so a failed call can be replayed like-for-like
    and compared with a working one. The headers logged are the
    ones actually sent: requests adds User-Agent / Accept-Encoding
    / Connection on top of the headers passed here, and the
    User-Agent is exactly the kind of difference that decides
    whether a server answers or 500s (a browser fetch of the same
    URL worked while Cadence's identical query 500d, 2026-12-03).
    On a non-200 response logs the status code, content-type and
    the response body (first 2000 chars — the 500's body is the
    evidence that matters); on a transport failure logs the
    exception type and message. Returns the response unchanged;
    the caller decides what the status means. ``log`` is a
    ``log(level, message)`` callable or None (callers without a
    job log, and tests, pass None). No secret is ever sent to
    audnexus — no key, no auth header — so none can leak into
    these lines.
    """
    headers = {"Accept": "application/json"}
    # Prepare through a Session so the logged headers are the ones
    # actually sent — requests.get() builds an identical
    # PreparedRequest internally (same session defaults), so this
    # is what goes over the wire, User-Agent included.
    prepared = requests.Session().prepare_request(
        requests.Request("GET", url, params=params, headers=headers))
    if log is not None:
        log("INFO",
            f"audnexus request: GET {prepared.url} "
            f"params={params or {}} headers={dict(prepared.headers)}")
    try:
        resp = requests.get(url, params=params, timeout=TIMEOUT,
                            headers=headers)
    except requests.RequestException as exc:
        if log is not None:
            log(error_level,
                f"audnexus request failed: {type(exc).__name__}: {exc} "
                f"(GET {prepared.url})")
        raise
    if resp.status_code != 200:
        if log is not None:
            body = (getattr(resp, "text", "") or "")[:2000]
            ctype = (getattr(resp, "headers", None) or {}).get(
                "Content-Type", "")
            log(error_level,
                f"audnexus error response: HTTP {resp.status_code} "
                f"content-type={ctype} body={body}")
    return resp


def _parse_json(log, resp, url, *, level="ERROR"):
    """resp.json() with the body logged when it is not JSON — a
    200 with a garbage body is otherwise invisible."""
    try:
        return resp.json()
    except ValueError as exc:
        if log is not None:
            body = (getattr(resp, "text", "") or "")[:2000]
            log(level,
                f"audnexus bad JSON response: {type(exc).__name__}: {exc} "
                f"(HTTP {resp.status_code} GET {url}) body={body}")
        raise


def _fetch_chapters(asin: str, api_url: str, log=None) -> list:
    """Chapters live on ``GET /books/<ASIN>/chapters``, not in the
    book record. Best-effort: any failure (404, timeout, bad JSON)
    just means no chapter list — never an error for the caller.
    The request and its outcome are logged at INFO level (not
    ERROR) so a missing chapter list stays visible without
    looking like a failure."""
    try:
        resp = _audnexus_get(
            log, f"{api_url.rstrip('/')}/books/{asin}/chapters",
            error_level="INFO")
        if resp.status_code != 200:
            return []
        data = _parse_json(log, resp, f"/books/{asin}/chapters",
                           level="INFO")
        chapters = data.get("chapters") if isinstance(data, dict) else None
        return chapters if isinstance(chapters, list) else []
    except Exception:
        return []


def _normalise_chapters(raw: list | None) -> list[dict]:
    """Raw audnexus chapter entries -> Cadence's chapter shape
    ({title, start, length, start_sec, length_sec})."""
    chapters = []
    for ch in raw or []:
        if isinstance(ch, dict):
            start_sec, length_sec = _chapter_seconds(ch)
            chapters.append({
                "title": ch.get("title", ""),
                "start": ch.get("startTimeMs", ch.get("start", 0)),
                "length": ch.get("lengthMs", ch.get("length", 0)),
                "start_sec": start_sec,
                "length_sec": length_sec,
            })
    return chapters


def normalise(book: dict) -> dict:
    """Flatten one audnexus book object into Cadence's metadata shape."""
    series_name, series_pos = "", ""
    series = book.get("series") or []
    if series:
        first = series[0] if isinstance(series[0], dict) else {}
        series_name = first.get("name", "") or ""
        series_pos = str(first.get("position", "") or "")
    if not series_name:
        # The series list is null for real books (Fyre, Flyte),
        # but seriesPrimary carries the same facts.
        primary = book.get("seriesPrimary") or {}
        if isinstance(primary, dict):
            series_name = primary.get("name", "") or ""
            series_pos = str(primary.get("position", "") or "")

    year = ""
    for key in ("releaseDate", "publicationDate", "publishedDate"):
        val = book.get(key)
        if val:
            year = str(val)[:4]
            break

    chapters = _normalise_chapters(book.get("chapters"))

    runtime_seconds = _runtime_seconds(book)
    if runtime_seconds is None and chapters:
        # No total given, but chapters add up to one.
        total = sum(c["length_sec"] for c in chapters)
        if total > 0:
            runtime_seconds = total

    return {
        "asin": book.get("asin", ""),
        "title": book.get("title", ""),
        "subtitle": book.get("subtitle", ""),
        "author": _first_name(book.get("authors")),
        "authors": _all_names(book.get("authors")),
        "narrator": _first_name(book.get("narrators")),
        "narrators": _all_names(book.get("narrators")),
        "series": series_name,
        "series_position": series_pos,
        "genres": _all_names(book.get("genres")),
        "genre": _first_name(book.get("genres")),
        "year": year,
        "description": book.get("description", "") or book.get("summary", ""),
        "cover_url": book.get("image", "") or "",
        "chapters": chapters,
        "runtime_seconds": runtime_seconds,
        "runtime_minutes": (runtime_seconds / 60.0
                            if runtime_seconds else None),
        "source": "audnexus",
    }


def fetch_by_asin(asin: str, api_url: str = DEFAULT_API_URL,
                  log=None) -> dict:
    """Fetch one book by ASIN. Raises requests / ValueError on failure.

    Returns the normalised dict. When ``log`` is given (a
    ``log(level, message)`` callable, e.g. the job log), the exact
    request and — on failure — the status code and response body
    are logged before the exception propagates, so the caller's
    "lookup failed" line sits right after the evidence.
    """
    asin = (asin or "").strip().upper()
    if not asin:
        raise ValueError("No ASIN supplied for metadata lookup")
    url = f"{api_url.rstrip('/')}/books/{asin}"
    resp = _audnexus_get(log, url)
    if resp.status_code == 404:
        raise ValueError(f"audnexus: no book found for ASIN {asin} (HTTP 404)")
    resp.raise_for_status()
    data = _parse_json(log, resp, url)
    if not data or not data.get("title"):
        raise ValueError(f"audnexus: empty/incomplete response for ASIN {asin}")
    if not data.get("chapters"):
        data["chapters"] = _fetch_chapters(asin, api_url, log)
    result = normalise(data)
    result["asin"] = asin
    return result


def search_all(title: str, author: str = "",
               api_url: str = DEFAULT_API_URL, log=None) -> list[dict]:
    """All matches for a title/author search, normalised, best first
    as the API returns them. Chapters are NOT fetched here — the
    caller fetches them for the one edition it actually picks (see
    search_best), so a 5-edition search costs one request, not six.

    Raises on failure / no match. The search endpoint may return a
    list or a single object. When ``log`` is given, the exact
    request (``GET .../books/search?q=<title> <author>``) and —
    on failure — the status code and response body are logged
    before the exception propagates.
    """
    if not title:
        raise ValueError("No title supplied for metadata search")
    url = f"{api_url.rstrip('/')}/books/search"
    query = " ".join(p for p in (title.strip(), author.strip()) if p)
    resp = _audnexus_get(log, url, params={"q": query})
    resp.raise_for_status()
    data = _parse_json(log, resp, url)
    if isinstance(data, list):
        books = data
    elif isinstance(data, dict) and data.get("title"):
        books = [data]
    else:
        books = []
    if not books:
        raise ValueError(f"audnexus: no match for title '{title}'")
    return [normalise(b) for b in books if isinstance(b, dict)
            and b.get("title")]


def pick_best_edition(candidates: list[dict], duration_sec: float,
                      file_count: int | None = None) -> dict | None:
    """Pick the edition whose narration matches the files being
    processed. The same book is often re-recorded with a different
    narrator, and the readings run at different paces — so the
    runtime is the strongest clue, and the file count a weak second
    one (a CD-rip book's file count is often close to its chapter
    count). Returns the best candidate, or None when even the
    closest runtime is more than 25% off — then the search matched
    the wrong book, and the caller moves on without it rather than
    stamping the wrong narrator/chapters on the file.
    """
    duration = float(duration_sec or 0)
    if not candidates or duration <= 0:
        return None
    scored = []
    for cand in candidates:
        runtime = cand.get("runtime_seconds") or 0
        if not runtime:
            continue
        rel = abs(float(runtime) - duration) / duration
        if rel > 0.25:
            continue
        file_gap = None
        if file_count:
            file_gap = abs(len(cand.get("chapters") or []) - file_count)
        scored.append((rel, file_gap if file_gap is not None else 10 ** 9,
                       cand))
    if not scored:
        return None
    scored.sort(key=lambda s: (s[0], s[1]))
    return scored[0][2]


def search_best(title: str, author: str = "", duration_sec: float = 0,
                file_count: int | None = None,
                api_url: str = DEFAULT_API_URL, log=None) -> dict:
    """Search, then keep the edition that matches the files (see
    pick_best_edition) — with its chapter list fetched. Raises when
    nothing matches: the caller treats that as 'no lookup, move on',
    never as a blocker.
    """
    candidates = search_all(title, author, api_url, log)
    best = pick_best_edition(candidates, duration_sec, file_count)
    if best is None:
        raise ValueError(
            f"audnexus: no edition of '{title}' matches a "
            f"{duration_sec:.0f}s file closely enough to trust")
    if not best.get("chapters") and best.get("asin"):
        best["chapters"] = _normalise_chapters(
            _fetch_chapters(best["asin"], api_url, log))
        # Chapters can also supply the runtime when the record lacks it.
        if not best.get("runtime_seconds") and best["chapters"]:
            total = sum(c.get("length_sec") or 0 for c in best["chapters"])
            if total > 0:
                best["runtime_seconds"] = total
                best["runtime_minutes"] = total / 60.0
    return best


def search(title: str, author: str = "", api_url: str = DEFAULT_API_URL,
           log=None) -> dict:
    """Best-effort title/author search. Raises on failure / no match.

    The current API's search is ``GET /books/search?q=<query>``
    (one free-text query — title and author combined); the old
    ``/books?title=`` route 404s, so it is not used. When ``log``
    is given, the exact request and any error detail are logged.
    """
    candidates = search_all(title, author, api_url, log)
    book = candidates[0]
    if not book.get("chapters") and book.get("asin"):
        book["chapters"] = _normalise_chapters(
            _fetch_chapters(book["asin"], api_url, log))
    return book
