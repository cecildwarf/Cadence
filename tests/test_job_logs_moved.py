"""Logs live on the Logs tab, not on the Current book tab.

Cecil: "Move the logs to the log screen or if they are not needed
get rid of them. Logs go with logs why are they even on the review
screen?" The Current book tab used to carry its own log view (the
Progress <pre>) plus Copy log / Copy last error only / Plain-text
view / Download .log buttons. All of that is gone from the job tab
— the Logs tab already covered every one of those actions per job
(job picker, view, copy, copy-last-error, plain-text view,
download), so nothing was added there. No log data or logging was
deleted: the per-job log files and the /api/jobs/<id>/log and
/logs/<id>/text endpoints are untouched. The build progress bar on
the job tab stays — that is progress, not logs.
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    return open(os.path.join(ROOT, rel)).read()


def test_no_log_ui_on_job_tab():
    html = _read("templates/index.html")
    for gone in ('id="job-log"', 'id="copy-job-log"',
                 'id="copy-job-error"', 'id="text-job-log"',
                 'id="download-job-log"'):
        assert gone not in html, f"{gone} still on the job tab"
    assert "No build running yet." not in html


def test_no_job_log_code_in_app_js():
    js = _read("static/app.js")
    assert "loadJobLog" not in js
    assert '"job-log"' not in js and "'job-log'" not in js
    for gone in ("copy-job-log", "copy-job-error", "text-job-log",
                 "download-job-log"):
        assert gone not in js, gone


def test_job_progress_bar_still_on_job_tab():
    # Progress (bar + % + stage) is not logs — it stays on the job
    # tab, driven by the /api/jobs poll.
    html = _read("templates/index.html")
    js = _read("static/app.js")
    assert 'id="job-progress-wrap"' in html
    assert 'id="job-progress-fill"' in html
    assert '$("job-progress-fill").style.width' in js


def test_logs_tab_covers_everything_per_job():
    js = _read("static/app.js")
    # Job picker is populated from the job list.
    assert 'api("/api/jobs")' in js
    assert "$(\"log-job-select\")" in js
    # View a job's log (text, with level filter + search).
    assert '"/api/jobs/" + logJobId + "/log?format=text"' in js
    # Copy log / copy last error only, per job.
    assert '"/api/jobs/" + logJobId + "/log?format=pasteable"' in js
    assert '"/api/jobs/" + logJobId + "/log?format=last-error"' in js
    # Plain-text view, per job.
    assert '"/logs/" + logJobId + "/text"' in js
    # Download .log, per job.
    assert '"/api/jobs/" + logJobId + "/log?download=1"' in js


def test_per_job_log_endpoints_still_exist():
    # The buttons moved; the data and the routes they use did not.
    py = _read("app.py")
    assert '@app.route("/api/jobs/<job_id>/log")' in py
    assert '@app.route("/logs/<job_id>/text")' in py
    assert '@app.route("/api/logs/app")' in py
