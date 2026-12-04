"""
Cadence — build Plex collections for the series the batch scan
finds. One collection per series, in the AUDIOBOOK library
section only — never in a movie or TV section (standing scope
rule: Cadence touches audiobooks only).

How it works, per series the scan found (the per-series list
is the preview; building is user-initiated, via the "Build
collections in Plex" button — never automatic during the scan):
  1. Resolve the audiobook section: GET /library/sections,
     take the section of type 'artist'. Several 'artist'
     sections -> the one whose location holds the Plex folder;
     if that cannot be determined unambiguously, fail plainly
     and create NOTHING.
  2. Map the series' books to Plex albums: GET
     /library/sections/{id}/all?type=9, match each book's file
     path to an album's Media/Part file. Books not in Plex yet
     are reported as missing, never invented.
  3. One-book series are skipped (a one-book collection is
     pointless) and reported as such.
  4. Create or update: a collection with the series name
     already in the section (subtype 'album', not smart) is
     updated; otherwise one is created. Only MISSING items are
     added — items already in the collection are never added
     twice, and items are NEVER removed from a collection.
  5. Ordering: the Plex API has NO albumsort-based collection
     sort — ALBUMSORT is a per-album sort title for the library
     view, not a collection ordering. A collection orders its
     items by a stored custom order (collectionSort=2, "custom",
     plexapi's Collection.sortUpdate("custom")), arranged with
     moveItem calls. So after the items are in place, the
     collection's sort is set to custom and any item out of
     reading order is moved after its reading-order predecessor
     until the stored order matches the series order.

Plex API shapes used (verified against the plexapi source and
the Plex developer docs; the Plex URL + token come from
Settings, the same plumbing as backoff.fetch_plex_sessions —
GET <plex-url>/status/sessions with X-Plex-Token):
  GET  /                                    machineIdentifier
  GET  /library/sections                    sections (+ Location/@path)
  GET  /library/sections/{id}/all?type=9    albums (+ Media/Part/@file)
  GET  /library/sections/{id}/collections   collections in a section
  POST /library/collections?uri=server://{machine}/com.plexapp.plugins.library/library/metadata/{k1},{k2}&type=9&title={name}&smart=0&sectionId={id}
  GET  /library/collections/{id}/items      current items, in order
  PUT  /library/collections/{id}/items?uri=server://{machine}/com.plexapp.plugins.library/library/metadata/{k1},{k2}
  PUT  /library/metadata/{id}?collectionSort.value=2&collectionSort.locked=1
  PUT  /library/collections/{id}/items/{item}/move?after={other}

Live verification against the real Plex is NOT possible from
this VM (the hop to Juggernaut returns 401 — Tailscale is the
fix for that, and it is for Syl's access, not Cadence's).
The request shapes above are verified instead against a local
mock Plex server in tests/test_plex_collections.py, asserting
method, path, params and the X-Plex-Token header; live
verification on the home server is the final proof.
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET

import requests

# Plex search type for an album (an audiobook in a music
# library). Collections of audiobooks are album collections.
ALBUM_TYPE = 9
# collectionSort: 0 release, 1 alpha, 2 custom. Custom is the
# stored order, arranged with moveItem — the only ordering the
# Plex API offers for a collection. (There is no albumsort
# ordering in the API.)
COLLECTION_SORT_CUSTOM = 2


class PlexError(Exception):
    """A Plex call failed, or the Plex side could not be resolved
    (no audiobook section, ambiguous section, book not in Plex).
    The message is plain text for the results view."""


class PlexClient:
    """Minimal Plex HTTP client: the Plex URL + token from
    Settings, X-Plex-Token header, XML responses — the same
    plumbing as backoff.fetch_plex_sessions."""

    def __init__(self, url: str, token: str, timeout: int = 10):
        self.base = (url or "").strip().rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        self._machine_id: str | None = None

    def _request(self, method: str, path: str,
                 params: dict | None = None) -> ET.Element:
        if not self.base:
            raise PlexError("No Plex server URL configured.")
        try:
            resp = requests.request(
                method, self.base + path,
                headers={"X-Plex-Token": self.token,
                         "Accept": "application/xml"},
                params=params or {}, timeout=self.timeout)
            resp.raise_for_status()
        except requests.RequestException as exc:
            raise PlexError(f"Plex request failed: {exc}") from exc
        try:
            return ET.fromstring(resp.content)
        except ET.ParseError as exc:
            raise PlexError(
                f"Plex returned unparseable XML: {exc}") from exc

    def get(self, path: str, params: dict | None = None) -> ET.Element:
        return self._request("GET", path, params)

    def post(self, path: str, params: dict | None = None) -> ET.Element:
        return self._request("POST", path, params)

    def put(self, path: str, params: dict | None = None) -> ET.Element:
        return self._request("PUT", path, params)

    def machine_identifier(self) -> str:
        """The server's machineIdentifier (GET /), cached — it
        goes into every item uri."""
        if self._machine_id is None:
            root = self.get("/")
            self._machine_id = (root.attrib.get("machineIdentifier")
                                or "").strip()
            if not self._machine_id:
                raise PlexError(
                    "Plex did not return a machine identifier.")
        return self._machine_id

    def uri_root(self) -> str:
        return ("server://" + self.machine_identifier()
                + "/com.plexapp.plugins.library")


def _norm(path: str) -> str:
    """A file path for comparison: normalised, no trailing
    separator. Plex reports paths as the server sees them; on
    the home server that is the same filesystem Cadence writes to,
    so the paths should match exactly after normalising."""
    return os.path.normpath(path or "")


def _path_related(location: str, output_dir: str) -> bool:
    """True when a section location is the Plex folder, holds it,
    or sits inside it — i.e. the section could be the one the
    completed books live in."""
    loc = _norm(location)
    out = _norm(output_dir)
    if not loc or not out:
        return False
    if loc == out:
        return True
    return (out.startswith(loc + os.sep)
            or loc.startswith(out + os.sep))


def find_audiobook_section(client: PlexClient,
                           output_dir: str) -> dict:
    """The audiobook library section: a section of type 'artist'
    from GET /library/sections. Exactly one 'artist' section ->
    it. Several -> the one whose location holds the Plex folder.
    No 'artist' section, or several with no location match ->
    PlexError, plainly, and nothing is created. Movie ('movie')
    and TV ('show') sections are never candidates — Cadence
    touches audiobooks only."""
    root = client.get("/library/sections")
    sections = []
    for directory in root.iter("Directory"):
        locations = []
        for location in directory.iter("Location"):
            path = (location.attrib.get("path") or "").strip()
            if path:
                locations.append(path)
        sections.append({
            "key": (directory.attrib.get("key") or "").strip(),
            "type": (directory.attrib.get("type") or "").strip(),
            "title": (directory.attrib.get("title") or "").strip(),
            "locations": locations,
        })
    artists = [s for s in sections if s["type"] == "artist"
               and s["key"]]
    if not artists:
        raise PlexError(
            "No audiobook section found in Plex — create the "
            "collections by hand.")
    if len(artists) == 1:
        return artists[0]
    matches = [s for s in artists
               if any(_path_related(loc, output_dir)
                      for loc in s["locations"])]
    if len(matches) == 1:
        return matches[0]
    raise PlexError(
        f"Found {len(artists)} audiobook sections in Plex and "
        "could not tell which one holds the Plex folder — "
        "create the collections by hand.")


def list_albums(client: PlexClient, section_id: str) -> dict:
    """Albums in a section (GET .../all?type=9): {file path:
    ratingKey}. An album with no media file is skipped."""
    root = client.get(f"/library/sections/{section_id}/all",
                      params={"type": ALBUM_TYPE})
    albums: dict[str, str] = {}
    for directory in root.iter("Directory"):
        key = (directory.attrib.get("ratingKey") or "").strip()
        if not key:
            continue
        part = directory.find("Media/Part")
        if part is None:
            continue
        path = (part.attrib.get("file") or "").strip()
        if path:
            albums[_norm(path)] = key
    return albums


def list_collections(client: PlexClient, section_id: str) -> list[dict]:
    """Collections in a section: [{ratingKey, title, subtype,
    smart}]."""
    root = client.get(f"/library/sections/{section_id}/collections")
    out = []
    for directory in root.iter("Directory"):
        out.append({
            "ratingKey": (directory.attrib.get("ratingKey")
                          or "").strip(),
            "title": (directory.attrib.get("title") or "").strip(),
            "subtype": (directory.attrib.get("subtype") or "").strip(),
            "smart": (directory.attrib.get("smart") or "0") == "1",
        })
    return [c for c in out if c["ratingKey"]]


def collection_items(client: PlexClient,
                     collection_id: str) -> list[str]:
    """The rating keys in a collection, in their current stored
    order (GET /library/collections/{id}/items)."""
    root = client.get(f"/library/collections/{collection_id}/items")
    keys = []
    for directory in root.iter("Directory"):
        key = (directory.attrib.get("ratingKey") or "").strip()
        if key:
            keys.append(key)
    return keys


def _item_uri(client: PlexClient, rating_keys: list[str]) -> str:
    """One uri carrying several items, comma-separated — the
    shape plexapi's addItems/_create use."""
    return (client.uri_root() + "/library/metadata/"
            + ",".join(rating_keys))


def create_collection(client: PlexClient, section_id: str,
                      title: str, rating_keys: list[str]) -> str:
    """POST /library/collections. Plex requires at least one
    item at creation, so this is only called with books already
    found in Plex. Returns the new collection's ratingKey."""
    if not rating_keys:
        raise PlexError(
            f"Cannot create the {title!r} collection with no books.")
    root = client.post("/library/collections", params={
        "uri": _item_uri(client, rating_keys),
        "type": ALBUM_TYPE,
        "title": title,
        "smart": 0,
        "sectionId": section_id,
    })
    for directory in root.iter("Directory"):
        key = (directory.attrib.get("ratingKey") or "").strip()
        if key:
            return key
    raise PlexError(
        f"Plex created the {title!r} collection but did not "
        "return its id.")


def add_items(client: PlexClient, collection_id: str,
              rating_keys: list[str]) -> None:
    """PUT .../items — appends the given items (in the given
    order) to an existing collection."""
    if not rating_keys:
        return
    client.put(f"/library/collections/{collection_id}/items",
               params={"uri": _item_uri(client, rating_keys)})


def set_custom_sort(client: PlexClient, collection_id: str) -> None:
    """Order the collection by its stored custom order
    (collectionSort=2), locked so a later scan does not
    rearrange it. This is plexapi's sortUpdate("custom"):
    PUT /library/metadata/{id}?collectionSort.value=2
    &collectionSort.locked=1."""
    client.put(f"/library/metadata/{collection_id}", params={
        "collectionSort.value": COLLECTION_SORT_CUSTOM,
        "collectionSort.locked": 1,
    })


def move_item(client: PlexClient, collection_id: str,
              item_key: str, after_key: str | None) -> None:
    """Move one item after another in the collection
    (PUT .../items/{item}/move?after={other}); after=None moves
    it to the front."""
    params = {"after": after_key} if after_key else None
    client.put(
        f"/library/collections/{collection_id}/items/{item_key}/move",
        params=params)


def ensure_order(client: PlexClient, collection_id: str,
                 desired_keys: list[str]) -> int:
    """Arrange the collection's stored order to match the
    reading order. Reads the current order, then moves each
    item that is out of place after its reading-order
    predecessor — items already in place are never moved, and
    items in the collection that are not part of this series
    are left exactly where they are (never removed). Returns
    the number of moves made."""
    current = collection_items(client, collection_id)
    if any(key not in current for key in desired_keys):
        raise PlexError(
            "Collection is missing books that should be in it.")
    moves = 0
    for index, key in enumerate(desired_keys):
        if current[index] == key:
            continue
        after = desired_keys[index - 1] if index > 0 else None
        move_item(client, collection_id, key, after)
        current.remove(key)
        current.insert(index, key)
        moves += 1
    return moves


def build_collections(plex_url: str, token: str, output_dir: str,
                      series_list: list, log=None) -> dict:
    """Build/update one Plex collection per series in the
    audiobook section. ``series_list`` is the scan's per-series
    list ([{"series", "books": [{"title", "author", "position",
    "rel_path"}]}] — books already in reading order).

    Returns {"ok", "section" ({key, title} | None), "results":
    [{series, status, added, total, missing, reason}]} where
    status is "created" | "updated" | "skipped" | "failed".
    "skipped" covers one-book series and books not in Plex yet.
    Never raises for a per-series failure — the failure is
    reported in that series' result and the rest still run.
    A section that cannot be resolved, or Plex being
    unreachable, fails the whole run (ok False, plain error)
    before anything is created.
    """
    def _log(stage, level, msg, **kw):
        if log is not None:
            log(stage, level, msg, **kw)

    if not (plex_url or "").strip() or not (token or "").strip():
        return {"ok": False, "section": None, "results": [],
                "error": "Plex not configured — set the Plex URL "
                         "and token in Settings."}
    output_dir = (output_dir or "").strip()
    if not output_dir:
        return {"ok": False, "section": None, "results": [],
                "error": "Plex folder not set."}
    client = PlexClient(plex_url, token)
    try:
        section = find_audiobook_section(client, output_dir)
        albums = list_albums(client, section["key"])
        collections = list_collections(client, section["key"])
    except PlexError as exc:
        return {"ok": False, "section": None, "results": [],
                "error": str(exc)}
    results: list[dict] = []
    for entry in series_list or []:
        name = ((entry or {}).get("series") or "").strip()
        books = (entry or {}).get("books") or []
        if not name or not isinstance(books, list):
            results.append({"series": name or "(unknown series)",
                            "status": "skipped", "added": 0,
                            "total": 0, "missing": [],
                            "reason": "Bad series entry."})
            continue
        # Map the series' books (in reading order) to Plex
        # rating keys by file path.
        keys: list[str] = []
        missing: list[str] = []
        seen_keys: set[str] = set()
        for book in books:
            rel = ((book or {}).get("rel_path") or "").strip()
            title = ((book or {}).get("title") or "").strip()
            full = _norm(os.path.join(output_dir, rel)) if rel else ""
            key = albums.get(full) if full else None
            if key is None and full:
                key = albums.get(_norm(os.path.realpath(full)))
            if key and key not in seen_keys:
                seen_keys.add(key)
                keys.append(key)
            else:
                missing.append(title or rel or "(unknown book)")
        total = len(books)
        if len(keys) < 2:
            if total <= 1:
                reason = ("Only one book in the series — a "
                          "one-book collection is pointless.")
            elif len(keys) == 1:
                reason = ("Only one book found in Plex — the "
                          "rest are not in Plex yet.")
            else:
                reason = "No books found in Plex yet."
            results.append({"series": name, "status": "skipped",
                            "added": 0, "total": total,
                            "missing": missing, "reason": reason})
            continue
        existing = next(
            (c for c in collections
             if c["title"] == name and c["subtype"] == "album"
             and not c["smart"]),
            None)
        try:
            if existing is None:
                collection_id = create_collection(
                    client, section["key"], name, keys)
                set_custom_sort(client, collection_id)
                moves = ensure_order(client, collection_id, keys)
                collections.append({"ratingKey": collection_id,
                                    "title": name, "subtype": "album",
                                    "smart": False})
                results.append({"series": name, "status": "created",
                                "added": len(keys), "total": total,
                                "missing": missing, "reason": "",
                                "moves": moves})
                _log("build", "INFO",
                     f"Created Plex collection {name!r} "
                     f"({len(keys)} book(s))")
            else:
                collection_id = existing["ratingKey"]
                current = collection_items(client, collection_id)
                to_add = [k for k in keys if k not in current]
                if to_add:
                    add_items(client, collection_id, to_add)
                set_custom_sort(client, collection_id)
                moves = ensure_order(client, collection_id, keys)
                if not to_add and not moves:
                    results.append({"series": name,
                                    "status": "skipped", "added": 0,
                                    "total": total, "missing": missing,
                                    "reason": "Already complete in "
                                              "Plex."})
                else:
                    results.append({"series": name,
                                    "status": "updated",
                                    "added": len(to_add),
                                    "total": total, "missing": missing,
                                    "reason": "", "moves": moves})
                    _log("build", "INFO",
                         f"Updated Plex collection {name!r} "
                         f"(+{len(to_add)} book(s), {moves} move(s))")
        except PlexError as exc:
            results.append({"series": name, "status": "failed",
                            "added": 0, "total": total,
                            "missing": missing, "reason": str(exc)})
            _log("build", "ERROR",
                 f"Plex collection {name!r} failed: {exc}")
    return {"ok": True,
            "section": {"key": section["key"],
                        "title": section["title"]},
            "results": results}
