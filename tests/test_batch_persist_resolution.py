"""Batch tab: approve/skip resolutions must persist.

Approving a flagged problem applies the fix but never wrote the
resolution back to data/batch_scan.json, and Skip was purely
client-side (no server call at all) — so the next Batch-tab open
reloaded the saved state and every resolved card came back.
These tests scan real folders and call the real endpoints: an
approved row must leave the saved problems and join the saved
applied list (with the summary's fixed counts bumped and the
needs-approval total left as the scan-time anchor), a skipped
row must leave the saved problems with nothing else changed,
and a second approve of the same row must not duplicate the
applied entry. The frontend skip handler must POST to the new
skip endpoint instead of just removing the card.
"""
import json
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import batch_update as batch_mod
import build as build_mod
import cadence_logging as flog


def _make_m4b(path, title, author, year="", seconds=4, chapters=None,
              artist_sort="auto", genre="", album_sort=None, album=None):
    """Tone .m4b with real tags (+ chapters when given)."""
    from mutagen.mp4 import MP4
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta_path = path + ".ffmeta"
    build_mod.write_ffmetadata(
        chapters or [], meta_path,
        metadata={"title": title, "artist": author,
                  "album_artist": author, "date": year,
                  "album": album})
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-i", meta_path, "-map", "0:a",
                    "-map_metadata", "1", "-map_chapters", "1",
                    "-c:a", "aac", "-b:a", "128k", path],
                   check=True, timeout=120)
    os.remove(meta_path)
    sort = None
    if artist_sort is not None and author:
        if artist_sort == "auto":
            sort = batch_mod.author_sort_name(
                batch_mod.canonical_author(author))
        else:
            sort = artist_sort
    if sort or genre or album_sort:
        audio = MP4(path)
        if sort:
            audio["soaa"] = [sort]
        if genre:
            audio["©gen"] = [genre]
        if album_sort:
            audio["soal"] = [album_sort]
        audio.save()


def _lookup_none(monkeypatch):
    monkeypatch.setattr(app_mod, "_batch_lookup",
                        lambda title, author, duration: None)


@pytest.fixture(autouse=True)
def _freeze_runner():
    app_mod.QUEUE_RUNNER_ENABLED = False
    yield
    app_mod.QUEUE_RUNNER_ENABLED = True


@pytest.fixture()
def client(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    inbox = tmp_path / "inbox"
    out = tmp_path / "out"
    inbox.mkdir(parents=True)
    out.mkdir(parents=True)
    (data_dir / "temp").mkdir(parents=True)
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(data_dir / "settings.json"))
    app_mod.SETTINGS.update({
        "inbox_dir": str(inbox), "output_dir": str(out),
        "processed_dir": "", "review_dir": "",
        "temp_dir": str(data_dir / "temp"), "timezone": "UTC",
    })
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    yield app_mod.app.test_client(), tmp_path
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def _wait_done(c, timeout=60):
    """Poll the status endpoint until the scan finishes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = c.get("/api/batch-update/status")
        assert res.status_code == 200
        data = res.get_json()
        assert data["ok"] is True
        if data["status"] == "done":
            return data
        if data["status"] == "failed":
            raise AssertionError(
                f"scan failed: {data.get('error')}")
        time.sleep(0.2)
    raise AssertionError("scan did not finish")


def _scan(c):
    res = c.post("/api/batch-update/scan")
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["status"] in ("running", "done")
    return _wait_done(c)


def _approve(c, rows):
    res = c.post("/api/batch-update/approve", json={"rows": rows})
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    return data


def _skip(c, rows):
    res = c.post("/api/batch-update/skip", json={"rows": rows})
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    return data


def _status(c):
    res = c.get("/api/batch-update/status")
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["status"] == "done"
    return data


def _two_problems(client, monkeypatch):
    """Two books sharing one folder, carrying the same title tag
    with no part numbers: the folder cannot be told apart, so
    both are flagged and neither auto-applies — the Double or
    Nothing shape."""
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    mixed = out / "Angie Sage" / "Mixed"
    first = mixed / "Flyte [Septimus Heap 2].m4b"
    second = mixed / "Flyte [Septimus Heap 2] (copy).m4b"
    _make_m4b(first, "[2] Flyte", "Angie Sage", year="2013")
    _make_m4b(second, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert data["applied"] == []
    assert len(data["problems"]) == 2
    assert all(p["can_approve"] for p in data["problems"])
    assert data["summary"]["needs_approval"]["total"] == 2
    return c, tmp_path, data


def test_approve_persists_resolution(client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    first, second = data["problems"]
    done = _approve(c, [first])
    assert len(done["applied"]) == 1
    assert done["skipped"] == []
    # The next status read is what the tab loads on open: the
    # approved card must be gone for good, the other still there.
    after = _status(c)
    assert [p["path"] for p in after["problems"]] == [second["path"]]
    assert len(after["applied"]) == 1
    assert after["applied"][0]["path"] == done["applied"][0]["destination"]
    assert after["applied"][0]["applied"] == ["album", "albumsort", "move"]
    # The summary's fixed counts grew; the needs-approval total
    # stays the scan-time anchor ("1 of 2").
    assert after["summary"]["fixed"]["total"] == 1
    assert after["summary"]["fixed"]["move"] == 1
    assert after["summary"]["needs_approval"]["total"] == 2
    assert after["summary"]["already_fine"] == 0
    # The file really moved; the other book is untouched.
    assert not os.path.exists(first["path"])
    assert os.path.isfile(second["path"])


def test_approve_twice_is_safe(client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    first = data["problems"][0]
    done = _approve(c, [first])
    assert len(done["applied"]) == 1
    # Approving the same row again: the file has moved, so the
    # re-validation refuses it — but the fix is already in place
    # at the destination, so the approve reports success instead
    # of failing — and the applied entry is NOT duplicated in
    # the saved state (dedupe by final path).
    again = _approve(c, [first])
    assert len(again["applied"]) == 1
    assert again["applied"][0]["applied"] == ["album", "albumsort",
                                              "move"]
    assert again["skipped"] == []
    after = _status(c)
    assert len(after["applied"]) == 1
    assert after["summary"]["fixed"]["total"] == 1
    assert len(after["problems"]) == 1


def test_approve_skipped_row_stays_a_problem(client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    first = data["problems"][0]
    # Change the file since the scan: the title tag no longer
    # matches, so the approve is refused — and the row must
    # stay in the saved problems, still needing approval.
    from mutagen.mp4 import MP4
    audio = MP4(first["path"])
    audio["©nam"] = ["Something Else"]
    audio.save()
    done = _approve(c, [first])
    assert done["applied"] == []
    assert len(done["skipped"]) == 1
    assert done["skipped"][0]["reason"] == "Changed since scan."
    after = _status(c)
    assert [p["path"] for p in after["problems"]] == \
        [p["path"] for p in data["problems"]]
    assert after["applied"] == []
    assert after["summary"]["fixed"]["total"] == 0


def test_skip_persists(client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    first, second = data["problems"]
    done = _skip(c, [first])
    assert done == {"ok": True, "skipped": 1}
    after = _status(c)
    assert [p["path"] for p in after["problems"]] == [second["path"]]
    # Skipping moves nothing and fixes nothing.
    assert after["applied"] == []
    assert after["summary"]["fixed"]["total"] == 0
    assert after["summary"]["needs_approval"]["total"] == 2
    assert os.path.isfile(first["path"])
    assert os.path.isfile(second["path"])


def test_skip_requires_rows(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    res = c.post("/api/batch-update/skip", json={"rows": []})
    assert res.status_code == 400
    assert res.get_json()["ok"] is False
    res = c.post("/api/batch-update/skip", json={})
    assert res.status_code == 400
    assert res.get_json()["ok"] is False


def test_skip_handler_posts_to_server():
    """The skip button must persist the skip — a bare
    li.remove() lets the card resurrect on the next tab open."""
    src = open(os.path.join(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))),
        "static", "app.js"), encoding="utf-8").read()
    assert "api/batch-update/skip" in src
    assert 'querySelector("[data-deny]").addEventListener("click", async' in src


# --- One-time migration for pre-persistence states -----------------------

def _strip_migration_marker(tmp_path):
    """Drop the resolutions_persisted marker from the saved state,
    simulating a scan state from before resolutions were
    persisted (the Dec 4 state on Cecil's server)."""
    state_path = tmp_path / "data" / "batch_scan.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.pop("resolutions_persisted", None)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _apply_out_of_band(tmp_path, problem):
    """Apply a problem's fix directly (the pre-persistence
    approval: file moved + retagged, card still saved)."""
    done = batch_mod.apply_row(
        problem, str(tmp_path / "out"), str(tmp_path / "data" / "temp"),
        allow_overwrite=True)
    assert done["ok"] is True
    return done


def test_migration_clears_already_applied_card(client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    first, second = data["problems"]
    _strip_migration_marker(tmp_path)
    _apply_out_of_band(tmp_path, first)
    assert not os.path.exists(first["path"])
    # The first status read reconciles the stale card: gone from
    # the problems, credited to Fixed, marker set — and a second
    # read credits nothing twice.
    after = _status(c)
    assert [p["path"] for p in after["problems"]] == [second["path"]]
    assert len(after["applied"]) == 1
    assert after["applied"][0]["applied"] == ["album", "albumsort",
                                              "move"]
    assert after["summary"]["fixed"]["total"] == 1
    assert after["summary"]["needs_approval"]["total"] == 2
    saved = json.loads((tmp_path / "data" / "batch_scan.json")
                       .read_text(encoding="utf-8"))
    assert saved.get("resolutions_persisted") is True
    again = _status(c)
    assert len(again["applied"]) == 1
    assert again["summary"]["fixed"]["total"] == 1
    assert [p["path"] for p in again["problems"]] == [second["path"]]


def test_migration_leaves_pending_problem_alone(client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    _strip_migration_marker(tmp_path)
    after = _status(c)
    assert [p["path"] for p in after["problems"]] == \
        [p["path"] for p in data["problems"]]
    assert after["applied"] == []
    assert after["summary"]["fixed"]["total"] == 0
    # The marker is set even when nothing was resolved, so the
    # migration never re-runs.
    saved = json.loads((tmp_path / "data" / "batch_scan.json")
                       .read_text(encoding="utf-8"))
    assert saved.get("resolutions_persisted") is True


def test_migration_leaves_already_in_plex_alone(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Angie Sage" / "Flyte" / "Flyte [Septimus Heap 2].m4b"
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013")
    dest = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte [Septimus Heap 2].m4b"
    _make_m4b(dest, "[2] Flyte", "Angie Sage", year="2013")
    data = _scan(c)
    assert len(data["problems"]) == 1
    assert data["problems"][0]["reason"] == "Already in Plex"
    assert len(data["applied"]) == 1
    _strip_migration_marker(tmp_path)
    after = _status(c)
    # The destination copy already carries the right tags, but the
    # root copy still needs a home — the card must stay.
    assert len(after["problems"]) == 1
    assert after["problems"][0]["path"] == str(book)
    assert len(after["applied"]) == 1
    assert after["summary"]["fixed"]["total"] == 1
    assert after["summary"]["needs_approval"]["total"] == 1


def test_approve_already_applied_row_succeeds(client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    first, second = data["problems"]
    _strip_migration_marker(tmp_path)
    _apply_out_of_band(tmp_path, first)
    # Approve directly — no status read in between, so the
    # migration has not run yet. The row reports applied, not
    # skipped, and the card is gone on the next status read.
    res = _approve(c, [first])
    assert len(res["applied"]) == 1
    assert res["applied"][0]["applied"] == ["album", "albumsort",
                                            "move"]
    assert res["skipped"] == []
    after = _status(c)
    assert [p["path"] for p in after["problems"]] == [second["path"]]
    assert len(after["applied"]) == 1
    assert after["summary"]["fixed"]["total"] == 1


def test_approve_gone_file_without_matching_destination_stays_skipped(
        client, monkeypatch):
    c, tmp_path, data = _two_problems(client, monkeypatch)
    first = data["problems"][0]
    _strip_migration_marker(tmp_path)
    os.remove(first["path"])
    res = _approve(c, [first])
    assert res["applied"] == []
    assert len(res["skipped"]) == 1
    assert res["skipped"][0]["reason"] == "File is gone."
    after = _status(c)
    assert [p["path"] for p in after["problems"]] == \
        [p["path"] for p in data["problems"]]
    assert after["applied"] == []
    assert after["summary"]["fixed"]["total"] == 0


def test_migration_clears_retag_only_already_applied(client, monkeypatch):
    c, tmp_path = client
    _lookup_none(monkeypatch)
    out = tmp_path / "out"
    book = out / "Angie Sage" / "Septimus Heap" / \
        "2013 - Flyte [Septimus Heap 2]" / "Flyte [Septimus Heap 2].m4b"
    # The file already carries the proposed tags — the fix is
    # done, only the saved card is stale. No move: the file
    # still sits at its path.
    _make_m4b(book, "[2] Flyte", "Angie Sage", year="2013",
              album_sort="Septimus Heap - 02", album="[2] Flyte")
    problem = {
        "path": str(book),
        "rel_path": "Angie Sage/Septimus Heap/2013 - Flyte "
                    "[Septimus Heap 2]/Flyte [Septimus Heap 2].m4b",
        "filename": "Flyte [Septimus Heap 2].m4b",
        "author": "Angie Sage",
        "title": "Flyte",
        "current_title": "Flyte",
        "new_title": "[2] Flyte",
        "current_folder": "Angie Sage/Septimus Heap/2013 - Flyte "
                          "[Septimus Heap 2]",
        "new_folder": None,
        "destination": None,
        "series": "Septimus Heap",
        "series_position": 2,
        "series_source": "title",
        "changes": ["title", "album", "author", "albumsort"],
        "raw_author": "Sage, Angie",
        "current_artist_sort": "",
        "new_artist": "Angie Sage",
        "new_artist_sort": "Sage, Angie",
        "current_album_sort": "",
        "new_album_sort": "Septimus Heap - 02",
        "current_album": "",
        "new_album": "[2] Flyte",
        "current_genre": "",
        "new_genre": None,
        "folder_file_count": 1,
        "flag_reason": "Shares a folder with 1 other audiobook "
                       "(.m4b) — moving this book needs your yes",
        "needs_approval": True,
        "reason": "Shares a folder with 1 other audiobook (.m4b) "
                  "— moving this book needs your yes",
        "can_approve": True,
        "reason_kinds": ["multi_file_folder"],
    }
    state = {
        "status": "done", "stage": None,
        "started_at": None, "finished_at": None,
        "progress_scanned": 1, "progress_total": 1,
        "progress_applied": 0, "progress_problems": 1,
        "progress_already_fine": 0,
        "progress_fix_total": 0, "progress_fix_remaining": 0,
        "output_dir": str(out), "plex_configured": False,
        "scanned": 1, "already_fine": 0,
        "applied": [], "problems": [problem],
        "summary": batch_mod.summarize_results([], [problem], 0,
                                               scanned=1),
        "author_splits": [], "author_split_note": "",
        "series_list": [], "error": None,
    }
    (tmp_path / "data" / "batch_scan.json").write_text(
        json.dumps(state, indent=2), encoding="utf-8")
    after = _status(c)
    assert after["problems"] == []
    assert len(after["applied"]) == 1
    assert after["applied"][0]["applied"] == ["title", "album",
                                              "author", "albumsort"]
    assert after["summary"]["fixed"]["total"] == 1
    assert after["summary"]["needs_approval"]["total"] == 1
