"""Diagnostic logging for audnexus metadata lookups.

Cecil (2026-12-03): the Flyte lookup kept failing with a bare
``500 Server Error`` and there was no record of exactly what
was sent, so a like-for-like comparison with a working call was
impossible. These tests pin the diagnostics added for that:
every request logs method + full URL with the query string as
sent + params + headers, and every failure logs the status code
and response body (or the transport exception).

All HTTP here is mocked: unit tests must not touch the network.
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

import metadata as meta_mod

FYRE_BOOK = {
    "asin": "B00BW9HUF6",
    "title": "Septimus Heap, Book Seven: Fyre",
    "authors": [{"name": "Angie Sage"}],
    "narrators": [{"name": "Gerard Doyle"}],
    "series": None,
    "seriesPrimary": {"asin": "B0073X2974", "name": "Septimus Heap",
                      "position": "7"},
    "genres": [{"name": "Children's Fantasy"}],
    "releaseDate": "2013-04-16T00:00:00.000Z",
    "description": "The seventh book in the Septimus Heap series.",
    "image": "https://m.media-amazon.com/images/I/A19sagpwnjL.jpg",
    "runtimeLengthMin": 904,
    "chapters": [],
}


class _Resp:
    """Mocked requests response with the attributes the
    diagnostic logging reads (status, text, headers, json)."""

    def __init__(self, payload, status=200, text=None, headers=None):
        self._payload = payload
        self.status_code = status
        self.text = text if text is not None else ""
        self.headers = headers or {"Content-Type": "application/json"}

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(
                f"{self.status_code} Server Error for url: "
                "https://api.audnex.us/books/search?q=Flyte")


class _Log:
    """Collects (level, message) pairs passed as the log callback."""

    def __init__(self):
        self.lines = []

    def __call__(self, level, message):
        self.lines.append((level, message))

    def text(self):
        return "\n".join(f"{lvl} {msg}" for lvl, msg in self.lines)

    def levels(self):
        return [lvl for lvl, _ in self.lines]


def test_search_logs_exact_request_url_params_and_headers():
    log = _Log()
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp([dict(FYRE_BOOK)])):
        meta_mod.search_all("Flyte", log=log)
    req = [m for lvl, m in log.lines if "audnexus request:" in m]
    assert len(req) == 1
    # The full URL with the query string as requests will send it.
    assert ("GET https://api.audnex.us/books/search?q=Flyte"
            in req[0])
    assert "params={'q': 'Flyte'}" in req[0]
    # The headers logged are the ones actually sent — Accept as
    # passed, plus the session defaults requests adds (notably the
    # python-requests User-Agent: the remaining difference from a
    # browser fetch of the same URL).
    assert "'Accept': 'application/json'" in req[0]
    assert "'User-Agent': 'python-requests/" in req[0]
    assert "'Accept-Encoding': 'gzip, deflate'" in req[0]


def test_search_with_author_renders_combined_query_in_url():
    log = _Log()
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp([dict(FYRE_BOOK)])):
        meta_mod.search_all("Flyte", "Angie Sage", log=log)
    req = [m for lvl, m in log.lines if "audnexus request:" in m][0]
    # requests encodes the space as "+" — that is exactly what
    # goes over the wire (equivalent to %20 in a query string).
    assert "q=Flyte+Angie+Sage" in req
    assert "params={'q': 'Flyte Angie Sage'}" in req


def test_fetch_by_asin_logs_exact_book_url():
    log = _Log()
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp(dict(FYRE_BOOK))):
        meta_mod.fetch_by_asin("B00BW9HUF6", log=log)
    req = [m for lvl, m in log.lines if "audnexus request:" in m]
    assert any("GET https://api.audnex.us/books/B00BW9HUF6" in m
               for m in req)
    assert any("params={}" in m for m in req)


def test_chapters_fetch_logs_exact_request_url():
    log = _Log()
    book = dict(FYRE_BOOK)
    book["chapters"] = []

    def fake_get(url, **kw):
        if url.endswith("/chapters"):
            return _Resp({"chapters": []})
        return _Resp(book)

    with mock.patch.object(meta_mod.requests, "get", side_effect=fake_get):
        meta_mod.fetch_by_asin("B00BW9HUF6", log=log)
    req = [m for lvl, m in log.lines if "audnexus request:" in m]
    assert any("GET https://api.audnex.us/books/B00BW9HUF6/chapters" in m
               for m in req)


def test_http_500_logs_status_and_response_body():
    log = _Log()
    body = '{"error": "search exploded", "detail": "boom"}'
    err = _Resp({"error": "search exploded"}, status=500, text=body)
    with mock.patch.object(meta_mod.requests, "get", return_value=err):
        try:
            meta_mod.search_all("Flyte", log=log)
        except requests.HTTPError:
            pass
        else:
            raise AssertionError("search_all should have raised HTTPError")
    err_lines = [m for lvl, m in log.lines
                 if "audnexus error response:" in m]
    assert len(err_lines) == 1
    assert "HTTP 500" in err_lines[0]
    assert "search exploded" in err_lines[0]
    assert "boom" in err_lines[0]
    assert "content-type=application/json" in err_lines[0]
    # The request line comes first, so the two sit together in
    # the job log before the caller's "lookup failed" line.
    assert log.lines[0][1].startswith("audnexus request: GET ")


def test_http_500_body_is_capped_not_lost():
    log = _Log()
    body = "x" * 5000
    err = _Resp({}, status=500, text=body)
    with mock.patch.object(meta_mod.requests, "get", return_value=err):
        try:
            meta_mod.search_all("Flyte", log=log)
        except requests.HTTPError:
            pass
    err_line = [m for lvl, m in log.lines
                if "audnexus error response:" in m][0]
    logged_body = err_line.split("body=", 1)[1]
    assert len(logged_body) == 2000
    assert set(logged_body) == {"x"}


def test_fetch_by_asin_404_logs_status_and_body_then_raises_value_error():
    log = _Log()
    err = _Resp({"error": "Not Found"}, status=404,
                text='{"error": "Not Found"}')
    with mock.patch.object(meta_mod.requests, "get", return_value=err):
        try:
            meta_mod.fetch_by_asin("B00BW9HUF6", log=log)
        except ValueError as exc:
            assert "HTTP 404" in str(exc)
        else:
            raise AssertionError("fetch_by_asin should have raised")
    err_lines = [m for lvl, m in log.lines
                 if "audnexus error response:" in m]
    assert len(err_lines) == 1
    assert "HTTP 404" in err_lines[0]
    assert "Not Found" in err_lines[0]


def test_connection_error_logs_exception_type_and_message():
    log = _Log()
    with mock.patch.object(
            meta_mod.requests, "get",
            side_effect=requests.ConnectionError(
                "Name or service not known")):
        try:
            meta_mod.search_all("Flyte", log=log)
        except requests.ConnectionError:
            pass
        else:
            raise AssertionError("search_all should have raised")
    fail = [m for lvl, m in log.lines if "audnexus request failed:" in m]
    assert len(fail) == 1
    assert "ConnectionError" in fail[0]
    assert "Name or service not known" in fail[0]
    assert "GET https://api.audnex.us/books/search?q=Flyte" in fail[0]


def test_chapters_failure_is_logged_at_info_not_error():
    log = _Log()
    book = dict(FYRE_BOOK)
    book["chapters"] = []

    def fake_get(url, **kw):
        if url.endswith("/chapters"):
            return _Resp({"error": "Not Found"}, status=404,
                         text='{"error": "Not Found"}')
        return _Resp(book)

    with mock.patch.object(meta_mod.requests, "get", side_effect=fake_get):
        result = meta_mod.fetch_by_asin("B00BW9HUF6", log=log)
    assert result["chapters"] == []
    # The chapters request and its 404 are visible, but nothing
    # about the best-effort chapters fetch is an ERROR.
    assert "ERROR" not in log.levels()
    assert any("audnexus request:" in m and "/chapters" in m
               for _, m in log.lines)
    assert any("audnexus error response: HTTP 404" in m
               for _, m in log.lines)


def test_bad_json_response_logs_body():
    log = _Log()
    resp = _Resp(ValueError("No JSON object could be decoded"),
                 text="<html>not json</html>",
                 headers={"Content-Type": "text/html"})
    with mock.patch.object(meta_mod.requests, "get", return_value=resp):
        try:
            meta_mod.search_all("Flyte", log=log)
        except ValueError:
            pass
        else:
            raise AssertionError("search_all should have raised")
    bad = [m for lvl, m in log.lines if "audnexus bad JSON" in m]
    assert len(bad) == 1
    assert "<html>not json</html>" in bad[0]


def test_no_secret_appears_in_any_diagnostic_line():
    log = _Log()
    body = '{"error": "boom"}'
    err = _Resp({"error": "boom"}, status=500, text=body)
    with mock.patch.object(meta_mod.requests, "get", return_value=err):
        try:
            meta_mod.search_all("Flyte", log=log)
        except requests.HTTPError:
            pass
    # Also exercise the success + chapters paths so their lines
    # are covered by the same assertion.
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp(dict(FYRE_BOOK))):
        meta_mod.fetch_by_asin("B00BW9HUF6", log=log)
    blob = log.text().lower()
    for secret_word in ("token", "password", "secret", "authorization",
                        "api_key", "apikey", "plex"):
        assert secret_word not in blob, secret_word
    # The headers sent are Accept: application/json plus the
    # requests session defaults (User-Agent, Accept-Encoding,
    # Connection) — and no Authorization header, ever.
    assert "'accept': 'application/json'" in blob
    assert "'user-agent': 'python-requests/" in blob
    assert "authorization" not in blob


def test_no_log_callback_means_no_logging_and_no_behaviour_change():
    with mock.patch.object(meta_mod.requests, "get",
                           return_value=_Resp([dict(FYRE_BOOK)])):
        result = meta_mod.search_all("Flyte")
    assert result[0]["asin"] == "B00BW9HUF6"
    err = _Resp({}, status=500, text="boom")
    with mock.patch.object(meta_mod.requests, "get", return_value=err):
        try:
            meta_mod.search_all("Flyte")
        except requests.HTTPError:
            pass
        else:
            raise AssertionError("search_all should have raised HTTPError")
