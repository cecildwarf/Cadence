"""Sticky action bars: process buttons stay reachable on long books.

Cecil: "There were 200 files and I had to scroll to the bottom to
get to the process buttons." The Build / Cancel / Refresh buttons
used to sit below the whole file list on the Current book tab, so on
a 200-file book they were a long scroll away. They now live in a
sticky bar pinned to the bottom of the screen (same buttons, same
IDs/handlers — moved, not duplicated), with bottom padding so the
final rows can still be scrolled clear of the bar. The Cleanup tab
had the same problem (Delete sat below the safe list) and got the
same treatment.
"""
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    return open(os.path.join(ROOT, rel)).read()


class _StickyBarFinder(HTMLParser):
    """Records, for each button id, which divs enclose it.

    Tracks a stack of (tag, id, classes); for every <button id=...>
    remembers the enclosing section id and whether any ancestor is
    a .sticky-actions div.
    """

    # Void elements never get an end tag — pushing them would wedge
    # the stack and every later button would look like it lives in
    # the first section.
    VOID = {"area", "base", "br", "col", "embed", "hr", "img",
            "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.buttons = {}

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        d = dict(attrs)
        classes = set((d.get("class") or "").split())
        self.stack.append((tag, d.get("id"), classes))
        if tag == "button" and d.get("id"):
            section = next(
                (s[1] for s in self.stack if s[0] == "section" and s[1]),
                None,
            )
            in_sticky = any("sticky-actions" in s[2] for s in self.stack)
            self.buttons[d["id"]] = {
                "section": section,
                "in_sticky": in_sticky,
            }

    def handle_endtag(self, tag):
        # Pop up to and including the matching tag; a stray close
        # must not wedge the stack either.
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def _buttons() -> dict:
    finder = _StickyBarFinder()
    finder.feed(_read("templates/index.html"))
    return finder.buttons


def test_job_buttons_each_appear_once_inside_sticky_bar():
    html = _read("templates/index.html")
    buttons = _buttons()
    for bid in ("build-btn", "cancel-job-btn", "refresh-job-btn"):
        assert html.count(f'id="{bid}"') == 1, f"{bid} must exist exactly once"
        assert bid in buttons, f"{bid} not found by parser"
        assert buttons[bid]["in_sticky"], f"{bid} must live in the sticky bar"
        assert buttons[bid]["section"] == "tab-job", f"{bid} must be in the Current book tab"


def test_job_sticky_bar_is_inside_job_body():
    # The bar is the last child of #job-body, so it is hidden when no
    # book is picked (job-body gets .hidden) and visible otherwise.
    html = _read("templates/index.html")
    body_start = html.index('id="job-body"')
    sticky_start = html.index("sticky-actions", body_start)
    job_section_end = html.index("</section>", body_start)
    assert body_start < sticky_start < job_section_end
    # And it comes after the file list, not before.
    assert html.index('id="file-list"') < sticky_start


def test_no_duplicate_in_flow_job_buttons():
    # The old in-flow row below the file list must be gone — one set
    # of actions only, so Build can never double-submit.
    html = _read("templates/index.html")
    assert "joins the queue" not in html
    assert "Refresh status" not in html  # bar label is the short "Refresh"


def test_build_label_fits_the_bar():
    js = _read("static/app.js")
    assert '$("build-btn").textContent = "🔨 Build .m4b";' in js
    assert "joins the queue" not in js


def test_handlers_still_attach_to_the_same_ids():
    js = _read("static/app.js")
    for bid in ("build-btn", "cancel-job-btn", "refresh-job-btn",
                "cleanup-delete"):
        assert f'$("{bid}").addEventListener("click"' in js, bid


def test_cleanup_delete_in_sticky_bar():
    html = _read("templates/index.html")
    buttons = _buttons()
    assert html.count('id="cleanup-delete"') == 1
    assert buttons["cleanup-delete"]["in_sticky"]
    assert buttons["cleanup-delete"]["section"] == "tab-cleanup"


def test_sticky_bar_css():
    css = _read("static/style.css")
    m = re.search(r"\.sticky-actions \{(.*?)\}", css, re.S)
    assert m, ".sticky-actions rule missing"
    rule = m.group(1)
    assert "position: sticky" in rule
    assert "bottom: 0" in rule
    assert "safe-area-inset-bottom" in rule
    assert "z-index" in rule
    # Scroll room equal to the bar height, so the final rows can be
    # scrolled fully clear of the stuck bar.
    assert re.search(r"#job-body, #tab-cleanup \{[^}]*padding-bottom: \d+px", css)


def test_app_js_parses():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    result = subprocess.run(
        [node, "--check", os.path.join(ROOT, "static/app.js")],
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
