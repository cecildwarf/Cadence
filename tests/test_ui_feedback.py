"""UI feedback tests: blank-field highlight + errors in Logs.

* A blank metadata field is highlighted amber (``field-missing``),
  so missing info is spotted at a glance instead of found by
  scrolling. Chapter-title inputs get the same treatment.
* No history errors on the main pages at all — a past error used
  to sit at the top of every screen as a short banner ("Metadata
  lookup failed"), long after the failure, including on Browse.
  Errors live only in the Logs tab, where "Recent errors" lists
  the full message and everything needed to fix it, with a ≤5-word
  summary computed server-side by ``cadence_logging.short_error``.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod
import cadence_logging as flog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    return open(os.path.join(ROOT, rel)).read()


def test_blank_metadata_fields_are_highlighted():
    css = _read("static/style.css")
    assert "input.field-missing" in css
    assert "textarea.field-missing" in css
    js = _read("static/app.js")
    assert "markMissingFields" in js
    assert "field-missing" in js
    for field in ("f-title", "f-author", "f-narrator", "f-series",
                  "f-series-pos", "f-year", "f-genre", "f-asin", "f-desc"):
        assert field in js, f"metadata field {field} not covered"
    assert "markMissingFields();" in js  # called when the job renders


def test_chapter_title_inputs_highlight_when_cleared():
    js = _read("static/app.js")
    assert '.chapter-title' in js
    assert 'classList.toggle("field-missing"' in js


def test_no_history_errors_on_main_pages():
    # No error banner of any kind on the main pages: a past error
    # used to sit at the top of every screen (the stale "Metadata
    # lookup failed" on Browse, long after the lookup). History
    # errors live only in the Logs tab's Recent errors.
    html = _read("templates/index.html")
    assert 'id="last-error-banner"' not in html
    js = _read("static/app.js")
    assert "last-error-banner" not in js
    assert "last-error-short" not in js
    assert "tap for details in Logs" not in js
    # loadHealth (the status refresh behind every main page) must
    # not fetch the error history at all.
    health = js.split("async function loadHealth()")[1].split("async function loadRecentErrors()")[0]
    assert "/api/logs/last-errors" not in health
    assert "errors[0]" not in health


def test_short_error_summaries():
    import cadence_logging as clog

    assert clog.short_error(
        "Metadata lookup failed (asin=none, title=Fyre, "
        "api=https://api.audnexus.com): HTTPSConnectionPool"
        "(host='api.audnexus.com', port=443): Max retries exceeded"
    ) == "Metadata lookup failed"
    assert clog.short_error("Build failed: ffmpeg exited with code 1") \
        == "Build failed"
    assert clog.short_error("Probe FAILED: /disks/x.mp3 is empty") \
        == "Probe FAILED"
    assert clog.short_error(
        "Could not read tags from /disks/x.mp3: mutagen error"
    ) == "Could not read tags from"
    assert clog.short_error("") == "Something failed"
    # Capped at five words, never more.
    assert len(clog.short_error(
        "One two three four five six seven eight").split()) == 5


def test_recent_errors_live_in_logs_tab():
    html = _read("templates/index.html")
    assert 'id="recent-errors"' in html
    js = _read("static/app.js")
    assert "loadRecentErrors" in js
    assert "/api/logs/last-errors" in js
    assert "Recent errors" in js
    # Shown when the Logs tab opens, not on every status refresh.
    assert 'if (name === "logs") { loadLogList(); loadRecentErrors(); }' in js


@pytest.fixture()
def client(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    saved_settings = dict(app_mod.SETTINGS)
    monkeypatch.setattr(app_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_mod, "JOBS_DIR", str(data_dir / "jobs"))
    monkeypatch.setattr(app_mod, "SETTINGS_PATH", str(data_dir / "settings.json"))
    flog.init_logging(str(data_dir))
    flog.set_timezone("UTC")
    yield app_mod.app.test_client()
    app_mod.SETTINGS.clear()
    app_mod.SETTINGS.update(saved_settings)


def test_last_errors_endpoint_still_serves_logs_tab(client):
    resp = client.get("/api/logs/last-errors")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["errors"] == []


def test_last_errors_endpoint_carries_short_summary(client):
    flog.log_error(
        "job1", "metadata",
        "Metadata lookup failed (asin=none, title=Fyre, "
        "api=https://api.audnexus.com): HTTPSConnectionPool"
        "(host='api.audnexus.com', port=443): Max retries exceeded")
    body = client.get("/api/logs/last-errors").get_json()
    assert len(body["errors"]) == 1
    err = body["errors"][0]
    assert err["short"] == "Metadata lookup failed"
    assert err["message"].startswith("Metadata lookup failed (asin=none")
    assert err["job_id"] == "job1"
