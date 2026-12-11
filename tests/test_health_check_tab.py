"""Health check tab naming.

The after-build health-review tab is called "Health check", not
"Review", so it can never be confused with the before-build order
review ("Needs review" in Queue, "Review & confirm" /
"Review order" in Current book). Only the words the user sees
changed — internal ids (data-tab="review", review-modal, ...)
stay as they are. The one exception is the held-book list:
health-list, distinct from the Queue tab's order-review
review-list. They once shared that id, so held-book cards
rendered into the Queue tab's hidden list and the Health check
tab showed a count with no books under it.
"""
import os
import re
import sys
from collections import Counter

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


def test_needs_review_section_sits_above_queue():
    """Review work comes first on the Queue tab: Cecil works
    through the holds (order + metadata) at the top, and once
    they are gone only the queue remains in front of him."""
    html = _read("templates/index.html")
    queue = html.split('id="tab-queue"', 1)[1].split('id="tab-review"', 1)[0]
    assert "<h3>Needs review</h3>" in queue
    assert "Needs order review" not in queue
    assert queue.index('id="needs-review-section"') \
        < queue.index('id="review-list"') \
        < queue.index("<h3>Building / queued</h3>") \
        < queue.index('id="queue-list"')
    assert "Review order" in html
    js = _read("static/app.js")
    assert "Review &amp; confirm" in js
    assert "NEEDS REVIEW" in js  # badge on review rows in Queue


def test_needs_review_section_hidden_when_empty():
    """With nothing to review, the whole section (heading
    included) disappears — no empty-state row in its place."""
    html = _read("templates/index.html")
    assert '<div id="needs-review-section" class="hidden">' in html
    js = _read("static/app.js")
    load_queue = js.split("async function loadQueue", 1)[1] \
        .split('$("queue-refresh")', 1)[0]
    assert '$("needs-review-section")' in load_queue
    assert 'rsection.classList.toggle("hidden", !review.length)' \
        in load_queue
    assert "Nothing waiting for review." not in load_queue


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


def test_template_has_no_duplicate_ids():
    """A duplicate id makes getElementById return the first match
    in document order — one tab silently renders into another
    tab's hidden element. That is exactly how the Health check
    tab lost its book cards; it must not recur."""
    html = _read("templates/index.html")
    ids = re.findall(r"""\bid\s*=\s*["']([^"']+)["']""", html)
    duplicates = [i for i, n in Counter(ids).items() if n > 1]
    assert duplicates == [], f"duplicate element ids: {duplicates}"


def test_health_and_order_review_lists_are_distinct():
    html = _read("templates/index.html")
    queue = html.split('id="tab-queue"', 1)[1].split('id="tab-review"', 1)[0]
    health = html.split('id="tab-review"', 1)[1].split('id="tab-batch"', 1)[0]
    assert 'id="review-list"' in queue       # Needs review
    assert 'id="health-list"' not in queue
    assert 'id="health-list"' in health      # held books
    assert 'id="review-list"' not in health
    js = _read("static/app.js")
    load_review = js.split("async function loadReview", 1)[1] \
        .split("function fmtAge", 1)[0]
    assert '$("health-list")' in load_review
    assert '$("review-list")' not in load_review
    load_queue = js.split("async function loadQueue", 1)[1] \
        .split('$("queue-refresh")', 1)[0]
    assert '$("review-list")' in load_queue
    assert '$("health-list")' not in load_queue


def test_open_in_health_check_focuses_the_book_card():
    js = _read("static/app.js")
    # The Jobs-tab button carries the job id through the tab switch.
    assert 'showTab("review", j.id)' in js
    assert "loadReview(focusJobId)" in js
    # Cards are identifiable by job, scrolled to, and highlighted
    # briefly.
    assert "li.dataset.jobId = j.id" in js
    assert "scrollIntoView" in js
    assert "health-focus" in js
    css = _read("static/style.css")
    assert "li.health-card.health-focus" in css
