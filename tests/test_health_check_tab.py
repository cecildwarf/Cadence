"""Health check tab naming.

The after-build health-review tab is called "Health check", not
"Review", so it can never be confused with the before-build order
review ("Needs order review" in Queue, "Review & confirm" /
"Review order" in Current book). Only the words the user sees
changed — internal ids (data-tab="review", review-list,
review-modal, ...) stay as they are.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    return open(os.path.join(ROOT, rel)).read()


def test_health_check_tab_label():
    html = _read("templates/index.html")
    assert "🩺 Health check" in html
    assert "<h2>🩺 Health check</h2>" in html
    assert "🔍 Review" not in html
    # The tab's internal wiring is untouched.
    assert 'data-tab="review"' in html
    assert 'id="tab-review"' in html


def test_order_review_keeps_its_name():
    html = _read("templates/index.html")
    assert "Needs order review" in html
    assert "Review order" in html
    js = _read("static/app.js")
    assert "Review &amp; confirm" in js
    assert "NEEDS REVIEW" in js  # badge on order-review rows in Queue


def test_health_check_strings_in_js():
    js = _read("static/app.js")
    assert "Open in Health check" in js
    assert "Open Health check" in js
    assert "Could not load Health check" in js
    assert "Nothing waiting for a health check." in js
    assert "need a health check" in js
    assert "🔍 Open in Review" not in js
    assert "Open Review" not in js
    assert "Could not load Review" not in js
