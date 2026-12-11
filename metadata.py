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
Sage`` returns exactly the Fyre record). The interactive lookup
may then re-search by an Audible ID (ASIN) embedded in the title
or source filename, and only then try Apple Books; both weaker
rungs run only when audnexus positively reports no title match.
Transport/HTTP failures do not trigger them, and batch/library
scans never use the interactive chain. If lookup
fails, the caller proceeds with manual fields — it is never
allowed to block a build. Diagnostic logging: every request goes through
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

import difflib
import html
import re
import unicodedata

import requests

DEFAULT_API_URL = "https://api.audnex.us"
APPLE_SEARCH_URL = "https://itunes.apple.com/search"
TIMEOUT = 15


class AudnexusNoMatchError(ValueError):
    """Audnexus answered successfully but has no matching book.

    This is deliberately distinct from transport/HTTP failures:
    only a positive no-match may trigger the interactive Apple
    Books fallback. It remains a ValueError for existing callers.
    """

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


def _names_list(items) -> list[str]:
    """Structured author/narrator names, order preserved.

    The joined ``authors`` string is kept for display/back-compat,
    but a comma-joined string cannot tell "Last, First" (one
    person) from a list of people — the list can.
    """
    names = []
    for it in items or []:
        name = it.get("name", "") if isinstance(it, dict) else str(it)
        name = " ".join(str(name or "").split()).strip()
        if name:
            names.append(name)
    return names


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


def _logged_get(log, url, params=None, *, error_level="ERROR",
                source="audnexus"):
    """One metadata GET with diagnostic logging.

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
    either service — no key, no auth header — so none can leak
    into these lines.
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
            f"{source} request: GET {prepared.url} "
            f"params={params or {}} headers={dict(prepared.headers)}")
    try:
        resp = requests.get(url, params=params, timeout=TIMEOUT,
                            headers=headers)
    except requests.RequestException as exc:
        if log is not None:
            log(error_level,
                f"{source} request failed: {type(exc).__name__}: {exc} "
                f"(GET {prepared.url})")
        raise
    if resp.status_code != 200:
        if log is not None:
            body = (getattr(resp, "text", "") or "")[:2000]
            ctype = (getattr(resp, "headers", None) or {}).get(
                "Content-Type", "")
            log(error_level,
                f"{source} error response: HTTP {resp.status_code} "
                f"content-type={ctype} body={body}")
    return resp


def _audnexus_get(log, url, params=None, *, error_level="ERROR"):
    return _logged_get(log, url, params=params,
                       error_level=error_level, source="audnexus")


def _parse_json(log, resp, url, *, level="ERROR", source="audnexus"):
    """resp.json() with the body logged when it is not JSON — a
    200 with a garbage body is otherwise invisible."""
    try:
        return resp.json()
    except ValueError as exc:
        if log is not None:
            body = (getattr(resp, "text", "") or "")[:2000]
            log(level,
                f"{source} bad JSON response: {type(exc).__name__}: {exc} "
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
        "author_list": _names_list(book.get("authors")),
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
        "source_label": "",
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
        raise AudnexusNoMatchError(
            f"audnexus: no match for title '{title}'")
    results = [normalise(b) for b in books if isinstance(b, dict)
               and b.get("title")]
    if not results:
        raise AudnexusNoMatchError(
            f"audnexus: no match for title '{title}'")
    return results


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


# ---------------------------------------------------------------------------
# Apple Books fallback (interactive lookup only)
# ---------------------------------------------------------------------------

def _clean_apple_title(title: str) -> str:
    """Apple storefront title -> book title.

    Removes edition/series packaging from the end, e.g.
    "(Unabridged)" or "(Some Series, Book 7)". Series facts are
    extracted separately, and only when explicitly stated.
    """
    cleaned = " ".join((title or "").split()).strip(" -–—")
    patterns = (
        r"\s*[\(\[]\s*(?:unabridged|abridged)\s*[\)\]]\s*$",
        r"\s*[\(\[][^\)\]]*\b(?:book|volume|vol\.?)\s*"
        r"(?:\d+(?:\.\d+)?|[ivxlcdm]+)\s*[\)\]]\s*$",
        r"\s*[\(\[][^\)\]]*\bseries\b[^\)\]]*[\)\]]\s*$",
        r"\s*[\(\[][^\)\]]*#\s*\d+(?:\.\d+)?\s*[\)\]]\s*$",
        r"\s*[\(\[][A-Za-z][^\)\]]*\s+\d+(?:\.\d+)?\s*[\)\]]\s*$",
        r"\s*:\s*[^:]+(?:\s+series)?\s*,\s*"
        r"(?:book|volume|vol\.?)\s*(?:\d+(?:\.\d+)?|[ivxlcdm]+)\s*$",
    )
    changed = True
    while changed:
        changed = False
        for pattern in patterns:
            new = re.sub(pattern, "", cleaned, flags=re.IGNORECASE).strip()
            if new != cleaned:
                cleaned = new
                changed = True
    return cleaned.strip(" -–—")


_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14",
    "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20",
}
_POSITION = (r"(?:\d+(?:\.\d+)?|" + "|".join(_NUMBER_WORDS) + r")")


def _normalise_series_position(value) -> str:
    text = str(value or "").strip().lower()
    if text in _NUMBER_WORDS:
        return _NUMBER_WORDS[text]
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        whole, dot, frac = text.partition(".")
        whole = str(int(whole))
        return f"{whole}.{frac}" if dot else whole
    return text if text else ""


def _clean_series_name(value: str) -> str:
    name = " ".join((value or "").split()).strip(" ,:;-–—'\"")
    name = re.sub(r"(?i)^the\s+", "", name)
    name = re.sub(r"(?i)\s+series$", "", name).strip(" ,:;-–—")
    # Marketing adjectives are not a series name.
    if name.lower() in {"hit", "bestselling", "best-selling", "popular"}:
        return ""
    if re.search(r"(?i)\b(?:edition|unabridged|abridged)\b", name):
        return ""
    return name


def _series_from_text(text: str) -> tuple[str, str]:
    """Explicit series statement in a title/description, or blanks."""
    if not text:
        return "", ""
    patterns = (
        # (Some Series, Book 7) / [Some Series Book 7]
        (r"[\(\[]\s*([^\(\)\[\]]+?)(?:\s+series)?\s*,?\s+"
         r"(?:book|volume|vol\.?)\s*(" + _POSITION + r")\s*[\)\]]",
         (1, 2)),
        # (Book 7 of the Some Series) / (Book Seven in Some Series)
        (r"[\(\[]\s*(?:book|volume|vol\.?)\s*(" + _POSITION + r")"
         r"\s+(?:of|in)\s+(?:the\s+)?([^\(\)\[\]]+?)(?:\s+series)?\s*[\)\]]",
         (2, 1)),
        # (Some Series #7)
        (r"[\(\[]\s*([^\(\)\[\]]+?)(?:\s+series)?\s*#\s*("
         + _POSITION + r")\s*[\)\]]", (1, 2)),
        # Title: Some Series, Book 7
        (r":\s*([^:]+?)(?:\s+series)?\s*,\s*"
         r"(?:book|volume|vol\.?)\s*(" + _POSITION + r")\s*$",
         (1, 2)),
        # Description: Book 7 of the Some Series series.
        (r"\b(?:book|volume|vol\.?)\s+(" + _POSITION + r")"
         r"\s+(?:of|in)\s+(?:the\s+)?"
         r"([A-Z][A-Za-z0-9'’.-]*"
         r"(?:\s+(?:of|and|the|[A-Z][A-Za-z0-9'’.-]*)){0,6})"
         r"\s+series\b", (2, 1)),
        # Description: the Some Series series, Book 7.
        (r"\b(?:the\s+)?([A-Z][A-Za-z0-9'’.-]*"
         r"(?:\s+(?:of|and|the|[A-Z][A-Za-z0-9'’.-]*)){0,6})"
         r"\s+series\s*,\s*(?:book|volume|vol\.?)\s+("
         + _POSITION + r")\b", (1, 2)),
    )
    for pattern, (name_group, pos_group) in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        name = _clean_series_name(match.group(name_group))
        position = _normalise_series_position(match.group(pos_group))
        if name and position:
            return name, position
    return "", ""


def _extract_apple_series(book: dict, raw_title: str,
                          description: str) -> tuple[str, str]:
    """Series only from an explicit field/statement on this edition."""
    name = ""
    position = ""
    for key in ("seriesName", "series_name"):
        if book.get(key):
            name = _clean_series_name(str(book[key]))
            break
    for key in ("seriesPosition", "series_position", "position"):
        if book.get(key) not in (None, ""):
            position = _normalise_series_position(book[key])
            break
    series = book.get("series")
    if isinstance(series, dict):
        name = name or _clean_series_name(str(series.get("name") or ""))
        position = position or _normalise_series_position(
            series.get("position"))
    elif isinstance(series, list) and series:
        first = series[0]
        if isinstance(first, dict):
            name = name or _clean_series_name(str(first.get("name") or ""))
            position = position or _normalise_series_position(
                first.get("position"))
        elif isinstance(first, str):
            found_name, found_pos = _series_from_text(first)
            name = name or found_name
            position = position or found_pos
    elif isinstance(series, str):
        found_name, found_pos = _series_from_text(series)
        name = name or found_name
        position = position or found_pos
    if name and position:
        return name, position
    for text in (raw_title, description):
        found_name, found_pos = _series_from_text(text)
        if found_name and found_pos:
            return found_name, found_pos
    # A name without a position (or vice versa) is not enough to
    # stamp series fields; leave both for manual entry.
    return "", ""


def _clean_apple_description(description: str) -> str:
    """Apple descriptions contain light HTML; store plain text."""
    text = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", description or "")
    text = re.sub(r"(?i)</\s*p\s*>", "\n\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _apple_narrator(description: str) -> str:
    """Only an explicit narration credit is reliable enough.

    Apple has no narrator field in search results. A description
    phrase such as "Narrated by Jane Doe." is usable; prose that
    merely mentions a performer is not guessed at.
    """
    match = re.search(
        r"\b(?:Narrated|Narration|Read|Performed)\s+by\s+"
        r"([A-Z][A-Za-zÀ-ÖØ-öø-ÿ'’.-]*"
        r"(?:\s+(?:and\s+)?[A-Z][A-Za-zÀ-ÖØ-öø-ÿ'’.-]*){0,5})"
        r"(?=\s*(?:\.|;|,|\n|$))",
        description or "")
    return match.group(1).strip().rstrip(".") if match else ""


def _match_text(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"^\s*\[\d+(?:\.\d+)?\]\s*", "", text)
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = " ".join(text.split())
    return re.sub(r"^(?:the|a|an)\s+", "", text)


def _title_variants(title: str) -> list[str]:
    cleaned = _clean_apple_title(title)
    raw_variants = [cleaned]
    # A subtitle after a colon/dash is packaging as often as it is
    # identity; compare both sides too. The title may equally be
    # the part after a series prefix ("Septimus Heap: Fyre").
    parts = re.split(r"\s*[:–—]\s*|\s+-\s+", cleaned, maxsplit=1)
    if len(parts) == 2:
        raw_variants.extend(parts)
    for variant in list(raw_variants):
        # Series packaging around the actual title, e.g.
        # "Septimus Heap, Book Seven Fyre" or "Fyre, Book 7".
        stripped = re.sub(
            r"^.+?,\s*(?:book|volume|vol\.?)\s*" + _POSITION +
            r"\s*[:\-–—]?\s+", "", variant, flags=re.IGNORECASE)
        stripped = re.sub(
            r"\s*,\s*(?:book|volume|vol\.?)\s*" + _POSITION +
            r"\s*$", "", stripped, flags=re.IGNORECASE)
        # Parenthetical packaging ("(Unabridged)", "(A Novel)").
        stripped = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*", " ",
                          stripped).strip()
        if stripped:
            raw_variants.append(stripped)
    variants = []
    for variant in raw_variants:
        matched = _match_text(variant)
        if matched and matched not in variants:
            variants.append(matched)
    return variants


# Words that carry no book identity. A match built only on these
# (plus one shared topical word) is not a match: "Christmas is for
# Children" vs "Santa Claus Is Coming to Town!: Christmas Stories
# for Kids + Christmas Jokes" scored 0.63 on character ratio alone
# — shared "christmas ... for ..." subsequence — and auto-queued
# the wrong book (2026-12-11). Distinctive-token evidence caps it.
_TITLE_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been",
    "for", "of", "to", "in", "on", "at", "by", "with", "and", "or",
    "as", "from", "into", "over", "under", "after", "before",
    "between", "through", "about", "against", "within", "without",
    "upon", "per", "via", "unabridged", "abridged", "edition",
    "novel", "audiobook",
}


def _distinctive_tokens(text: str) -> list[str]:
    return [t for t in text.split() if t not in _TITLE_STOPWORDS]


def _tokens_match(token_a: str, token_b: str) -> bool:
    """Same word, a truncation of it, or a near-typo of it.

    Audible filenames truncate the last title word ("100 Poems
    Every Chil", "Emotional Intelligen"), so a prefix of at least
    four letters counts; a high character ratio covers typos
    ("Poter"/"Potter"). Synonyms do not count: "children" is not
    "kids", and that difference is exactly what must flag.
    """
    if token_a == token_b:
        return True
    short, long = sorted((token_a, token_b), key=len)
    if len(short) >= 4 and long.startswith(short):
        return True
    return len(short) >= 4 and \
        difflib.SequenceMatcher(None, token_a, token_b).ratio() >= 0.85


def _distinctive_token_f1(query: str, candidate: str) -> float:
    """F1 over distinctive tokens, truncation/typo-aware.

    1.0 when both titles carry the same distinctive words;
    drops fast when only generic/topical words are shared.
    """
    q_tokens = _distinctive_tokens(query)
    c_tokens = _distinctive_tokens(candidate)
    if not q_tokens or not c_tokens:
        return 0.0
    pairs = []
    for i, q in enumerate(q_tokens):
        for j, c in enumerate(c_tokens):
            if _tokens_match(q, c):
                similarity = 1.0 if q == c else \
                    difflib.SequenceMatcher(None, q, c).ratio()
                pairs.append((similarity, i, j))
    pairs.sort(reverse=True)
    used_q, used_c, matched = set(), set(), 0
    for _similarity, i, j in pairs:
        if i in used_q or j in used_c:
            continue
        used_q.add(i)
        used_c.add(j)
        matched += 1
    if not matched:
        return 0.0
    return 2 * matched / (len(q_tokens) + len(c_tokens))


def _apple_title_score(query_title: str, candidate_title: str) -> float:
    best = 0.0
    for query in _title_variants(query_title):
        for candidate in _title_variants(candidate_title):
            if query == candidate:
                return 1.0
            ratio = difflib.SequenceMatcher(None, query, candidate).ratio()
            q_tokens, c_tokens = set(query.split()), set(candidate.split())
            containment = 0.0
            if q_tokens and c_tokens:
                overlap = len(q_tokens & c_tokens)
                if c_tokens < q_tokens and overlap == len(c_tokens):
                    # The query carries subtitle words the store
                    # title omits.
                    containment = 0.94 if len(c_tokens) >= 2 else 0.0
                elif q_tokens < c_tokens and overlap == len(q_tokens):
                    # Extra candidate words are only safe when they
                    # are generic packaging. "Title Returns" is a
                    # different book, not a subtitle variant — and
                    # the character ratio must not override that:
                    # a sequel suffix caps the score at plain
                    # containment instead of riding the ratio up.
                    extra = c_tokens - q_tokens
                    generic = {"a", "an", "the", "novel", "audiobook",
                               "unabridged", "abridged", "edition"}
                    if extra <= generic:
                        containment = 0.94
                    else:
                        best = max(best, overlap / max(len(q_tokens),
                                                       len(c_tokens)))
                        continue
                else:
                    containment = overlap / max(len(q_tokens),
                                                len(c_tokens))
            score = max(ratio, containment)
            # Shared generic words must not carry a match. When
            # neither title contains the other, cap the score by
            # distinctive-token evidence: a truncated Audible
            # filename ("100 Poems Every Chil" -> "...Child -and
            # adult- Should Know", token F1 0.73) keeps its ratio
            # score, while a topical-word collision ("Christmas
            # is for Children" vs the Santa Claus collection,
            # token F1 0.29) drops below every threshold.
            if not (q_tokens <= c_tokens or c_tokens <= q_tokens):
                score = min(score,
                            _distinctive_token_f1(query, candidate))
            best = max(best, score)
    return best


def _apple_author_agrees(query_author: str, candidate_author: str) -> bool:
    query = _match_text(query_author)
    candidate = _match_text(candidate_author)
    if not query:
        return True
    if not candidate:
        return False
    if query == candidate:
        return True
    q_tokens = {t for t in query.split() if len(t) > 1}
    c_tokens = {t for t in candidate.split() if len(t) > 1}
    if q_tokens and q_tokens <= c_tokens:
        return True
    # Surname agreement covers initial/full-name variations, but
    # a shared surname alone does not make two authors the same.
    q_parts, c_parts = query.split(), candidate.split()
    if q_parts[-1] == c_parts[-1]:
        if len(q_parts) == 1 or len(c_parts) == 1:
            return True
        q_first, c_first = q_parts[0], c_parts[0]
        if q_first == c_first:
            return True
        if len(q_first) == 1 and c_first.startswith(q_first):
            return True
        if len(c_first) == 1 and q_first.startswith(c_first):
            return True
    return False


def title_match_score(title_a: str, title_b: str) -> float:
    """0..1 title similarity, packaging-aware.

    Series prefixes ("[2] Title", "Series, Book Seven Title"),
    subtitles, and edition parentheticals do not count as a
    different title; a sequel suffix ("Title Returns") does.
    Shared by the Apple match-safety bar and the queue-time
    confidence comparison against a file's existing tags.
    """
    return _apple_title_score(title_a, title_b)


def split_author_names(value) -> list[str]:
    """Individual author names from a tag/catalog author value.

    Separators in the wild: ", ", "; ", " & ", " and ". The trap
    is sort form — "Smith, John" is ONE author, not two — so a
    comma chunk is only split into a list when every segment is
    a full name ("Richard Pink, Roxanne Emery"), or paired up
    sort-form style ("Smith, John, Doe, Jane" -> two authors).
    A structured list (audnexus ``author_list``) is taken as-is:
    its items are already individual people.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        names = []
        for item in value:
            name = item.get("name", "") if isinstance(item, dict) \
                else str(item or "")
            name = " ".join(name.split()).strip()
            if name:
                names.append(name)
        return names
    text = " ".join(str(value).split()).strip()
    if not text:
        return []
    names = []
    for chunk in re.split(r"\s*(?:;|&|\band\b)\s*", text,
                          flags=re.IGNORECASE):
        chunk = chunk.strip(" ,")
        if not chunk:
            continue
        segments = [s.strip() for s in chunk.split(",") if s.strip()]
        if len(segments) <= 1:
            names.append(chunk)
            continue
        if all(len(s.split()) >= 2 for s in segments):
            # Every segment is a full name: a genuine list.
            names.extend(segments)
            continue
        if len(segments) == 2:
            # "Last, First" (or "Last, First Middle"): one person.
            names.append(chunk)
            continue
        # Mixed shapes: pair sort-form segments greedily
        # ("Smith, John, Doe, Jane" / "Lear, Edward, Carroll,
        # Lewis, Stevenson, Robert Louis").
        i = 0
        while i < len(segments):
            segment = segments[i]
            if i + 1 < len(segments) and (
                    len(segment.split()) == 1
                    or len(segments[i + 1].split()) == 1):
                names.append(f"{segment}, {segments[i + 1]}")
                i += 2
            else:
                names.append(segment)
                i += 1
    return names


def record_author_names(record: dict) -> list[str]:
    """Author names a lookup record returned, in catalog order.

    Prefers the structured ``author_list``; falls back to
    splitting the joined ``authors`` string, then ``author``.
    """
    if not record:
        return []
    names = split_author_names(record.get("author_list"))
    if names:
        return names
    names = split_author_names(record.get("authors"))
    if names:
        return names
    return split_author_names(record.get("author"))


def matching_author(existing, returned_names) -> str | None:
    """The returned author that matches an existing author value.

    Any overlap is agreement: tags naming
    "Richard Pink, Roxanne Emery" agree with a search returning
    just "Richard Pink", and a search returning three authors
    agrees with tags naming the second. Returns the matched
    name in catalog spelling, or None when nothing overlaps
    (or there is no existing author to match against).
    """
    existing_names = split_author_names(existing)
    if not existing_names:
        return None
    for returned in split_author_names(returned_names):
        for name in existing_names:
            if _apple_author_agrees(name, returned):
                return returned
    return None


def choose_single_author(existing, returned_names) -> str:
    """The one author to keep from a lookup, or "" if none returned.

    Plex groups a multi-author string as its own author entity,
    so exactly one name survives: the one matching the existing
    tag when there is overlap, otherwise the first returned.
    """
    names = split_author_names(returned_names)
    if not names:
        return ""
    return matching_author(existing, names) or names[0]


def author_names_agree(author_a: str, author_b: str) -> bool:
    """True when two author values share at least one person.

    Either side may name several authors; any overlap agrees
    (initials and full names agree; a shared surname between two
    full names does not). An empty first author agrees with
    anything — there is no evidence to contradict.
    """
    if not split_author_names(author_a):
        return True
    return matching_author(author_a, author_b) is not None


def series_names_agree(series_a: str, series_b: str) -> bool:
    """True when two series names plausibly name the same series.

    Naming variants are common ("Pride and Pranks" vs "A Pride
    and Pranks Romance"), so token containment and near-identical
    spellings agree; genuinely different names do not.
    """
    name_a = _match_text(_clean_series_name(series_a or ""))
    name_b = _match_text(_clean_series_name(series_b or ""))
    if not name_a or not name_b:
        return False
    if name_a == name_b:
        return True
    tokens_a, tokens_b = set(name_a.split()), set(name_b.split())
    if tokens_a <= tokens_b or tokens_b <= tokens_a:
        return True
    return difflib.SequenceMatcher(None, name_a, name_b).ratio() >= 0.82


def parse_series_value(text: str) -> tuple[str, str]:
    """(series name, position) from a grouping-style tag value.

    Handles the shapes Cadence and Audible write: "Septimus Heap,
    Book 7", "Septimus Heap #7", "Book 7 of the Septimus Heap".
    A bare name with no position returns ("", "") — a name alone
    is not stamped as series evidence.
    """
    text = " ".join((text or "").split()).strip()
    if not text:
        return "", ""
    found = _series_from_text(text)
    if found[0]:
        return found
    patterns = (
        r"^(.+?)(?:\s+series)?\s*,\s*(?:book|volume|vol\.?)\s*("
        + _POSITION + r")\s*$",
        r"^(.+?)(?:\s+series)?\s+#\s*(" + _POSITION + r")\s*$",
        r"^(?:book|volume|vol\.?)\s+(" + _POSITION +
        r")\s+(?:of|in)\s+(?:the\s+)?(.+?)(?:\s+series)?\s*$",
    )
    for i, pattern in enumerate(patterns):
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        if i == 2:
            name = _clean_series_name(match.group(2))
            position = _normalise_series_position(match.group(1))
        else:
            name = _clean_series_name(match.group(1))
            position = _normalise_series_position(match.group(2))
        if name and position:
            return name, position
    return "", ""


def _apple_cover_url(book: dict) -> str:
    url = (book.get("artworkUrl100") or book.get("artworkUrl60")
           or "").strip()
    # Apple artwork URLs carry their pixel size; ask for a cover
    # large enough to embed rather than the 100px search thumbnail.
    return re.sub(r"/\d+x\d+bb(?=\.)", "/600x600bb", url)


def _apple_genres(book: dict) -> list[str]:
    """Apple category names only — never series or store sections."""
    values = []
    primary = (book.get("primaryGenreName") or "").strip()
    if primary:
        values.append(primary)
    raw = book.get("genres") or []
    if isinstance(raw, str):
        raw = [raw]
    for value in raw:
        if isinstance(value, dict):
            value = value.get("name") or ""
        value = str(value or "").strip()
        if value:
            values.append(value)
    genres = []
    seen = set()
    for value in values:
        if value.lower() in {"books", "audiobooks"}:
            continue
        if value.lower() not in seen:
            seen.add(value.lower())
            genres.append(value)
    return genres


def _apple_raw_title(book: dict) -> str:
    return (book.get("collectionName") or book.get("trackName")
            or "").strip()


def _normalise_apple(book: dict, edition: str = "audiobook") -> dict:
    raw_title = _apple_raw_title(book)
    description = _clean_apple_description(book.get("description") or "")
    is_audiobook = edition == "audiobook"
    narrator = _apple_narrator(description) if is_audiobook else ""
    author = (book.get("artistName") or "").strip()
    genres = _apple_genres(book)
    series, series_position = _extract_apple_series(
        book, raw_title, description)
    runtime_seconds = None
    if is_audiobook:
        try:
            millis = float(book.get("trackTimeMillis") or 0)
        except (TypeError, ValueError):
            millis = 0
        if millis > 0:
            runtime_seconds = millis / 1000.0
    label = ("Found on Apple Books — not in Audible's catalog"
             if is_audiobook else
             "Found on Apple Books (ebook edition) — "
             "not in Audible's catalog")
    return {
        "asin": "",
        "apple_id": str(book.get("collectionId") or book.get("trackId")
                        or ""),
        "apple_edition": edition,
        "title": _clean_apple_title(raw_title),
        "subtitle": "",
        "author": author,
        "authors": author,
        "author_list": split_author_names(author),
        "narrator": narrator,
        "narrators": narrator,
        "series": series,
        "series_position": series_position,
        "genres": "; ".join(genres),
        "genre": genres[0] if genres else "",
        "year": str(book.get("releaseDate") or "")[:4],
        "description": description,
        "cover_url": _apple_cover_url(book),
        "chapters": [],
        "runtime_seconds": runtime_seconds,
        "runtime_minutes": (runtime_seconds / 60.0
                            if runtime_seconds else None),
        "source": "apple-books",
        "source_label": label,
    }


def _search_apple_media(title: str, author: str, duration_sec: float,
                        media: str, log=None) -> dict:
    query = " ".join(p for p in (title.strip(), author.strip()) if p)
    resp = _logged_get(
        log, APPLE_SEARCH_URL,
        params={"term": query, "media": media, "limit": 25},
        source="apple-books")
    resp.raise_for_status()
    data = _parse_json(log, resp, APPLE_SEARCH_URL, source="apple-books")
    results = data.get("results") if isinstance(data, dict) else []
    if not isinstance(results, list):
        results = []
    if log is not None:
        log("INFO", f"apple-books {media} response: HTTP "
                    f"{resp.status_code}, {len(results)} result(s) "
                    f"for '{query}'")

    duration = float(duration_sec or 0)
    scored = []
    for raw in results:
        if not isinstance(raw, dict) or not _apple_raw_title(raw):
            continue
        candidate = _normalise_apple(raw, edition=media)
        title_score = _apple_title_score(title, _apple_raw_title(raw))
        if title_score < 0.88:
            continue
        # Any overlap agrees: a multi-author tag matches a
        # candidate naming one of them, and vice versa.
        if not author_names_agree(author, candidate["author"]):
            continue
        runtime = candidate.get("runtime_seconds") or 0
        runtime_gap = 0.0
        if duration > 0 and runtime:
            runtime_gap = abs(float(runtime) - duration) / duration
            if runtime_gap > 0.25:
                continue
        scored.append((title_score, -runtime_gap, candidate))
    if not scored:
        if log is not None:
            log("INFO", f"apple-books {media}: no confident match")
        raise ValueError(
            f"apple-books {media}: no confident match for title '{title}'")
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    chosen = scored[0][2]
    if log is not None:
        log("INFO", f"apple-books {media} match: '{chosen['title']}' by "
                    f"{chosen['author']} (title score "
                    f"{scored[0][0]:.2f})")
    return chosen


def search_apple_books(title: str, author: str = "",
                       duration_sec: float = 0, log=None) -> dict:
    """Search Apple Books for one confident match.

    Audiobook edition first; if that produces no confident match,
    the ebook edition is tried for the shared book fields. Both
    rungs use the same title/author safety bar (and the runtime
    guard when an audiobook runtime is known).
    """
    if not title:
        raise ValueError("No title supplied for Apple Books search")
    failures = []
    for media in ("audiobook", "ebook"):
        try:
            return _search_apple_media(
                title, author, duration_sec, media, log)
        except Exception as exc:  # noqa: BLE001 - try the next rung
            failures.append(exc)
            if log is not None and media == "audiobook":
                log("INFO", "apple-books audiobook rung did not "
                            "produce a match; trying ebook edition")
    raise failures[-1]


def search_with_apple_fallback(title: str, author: str = "",
                               duration_sec: float = 0,
                               api_url: str = DEFAULT_API_URL,
                               log=None, asin_texts=()) -> dict:
    """Interactive lookup chain, in order:

    1. audnexus title/author search;
    2. on a positive no-match, re-search by any Audible ID
       (ASIN) embedded in the title text or ``asin_texts`` (the
       job's source filenames — Audible downloads carry the ID,
       e.g. ``Double or Nothing_B0B8KTYGWF_LC_128_44100_Stereo``);
    3. only then Apple Books (audiobook, then ebook).

    Batch/library code must call search_best/search_all directly;
    this wrapper is intentionally only for the user-triggered
    Look up flow. An ASIN fetch that fails is logged and the chain
    continues to Apple — the title search already proved audnexus
    is reachable. If every rung misses, the original audnexus
    no-match error is re-raised so the manual-fields outcome is
    unchanged.
    """
    try:
        return search(title, author, api_url, log)
    except AudnexusNoMatchError as audnexus_exc:
        candidates: list[str] = []
        for text in (title, *(asin_texts or ())):
            asin = extract_asin(text or "")
            if asin and asin not in candidates:
                candidates.append(asin)
        for asin in candidates:
            if log is not None:
                log("INFO", "audnexus title search has no match; "
                            f"re-searching by Audible ID {asin} found "
                            "in the title/filename")
            # A failed ID attempt is one rung of a chain, not the
            # lookup failing — keep its diagnostics at INFO.
            asin_log = None
            if log is not None:
                asin_log = lambda level, msg: log(  # noqa: E731
                    "INFO" if level == "ERROR" else level, msg)
            try:
                result = fetch_by_asin(asin, api_url, asin_log)
            except Exception as asin_exc:  # noqa: BLE001 - next rung
                if log is not None:
                    log("INFO", f"Audible ID {asin} did not produce "
                                f"a match: {type(asin_exc).__name__}: "
                                f"{asin_exc}")
                continue
            result["source_label"] = f"Matched by Audible ID {asin}"
            if log is not None:
                log("INFO", f"Audible ID {asin} match: "
                            f"'{result.get('title')}' by "
                            f"{result.get('author')}")
            return result
        if log is not None:
            log("INFO", "audnexus has no match; trying Apple Books "
                        "as the secondary catalog")
        try:
            return search_apple_books(title, author, duration_sec, log)
        except Exception as apple_exc:  # noqa: BLE001 - preserve outcome
            if log is not None:
                log("INFO", f"apple-books fallback did not produce a "
                            f"match: {type(apple_exc).__name__}: {apple_exc}")
            raise audnexus_exc
