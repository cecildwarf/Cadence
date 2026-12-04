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
    for bid in ("build-btn", "cancel-job-btn", "refresh-job-btn"):
        assert html.count(f'id="{bid}"') == 1, f"{bid} must exist exactly once"


def test_full_labels_in_sticky_bar():
    # Cecil (2026-12-03): the short labels looked cramped and the
    # Build label clipped. The full labels stay — the layout fits
    # them, not the other way round.
    html = _read("templates/index.html")
    assert "Build .m4b (joins the queue)" in html
    assert "Cancel this job" in html
    assert "Refresh status" in html


def test_sticky_bar_two_row_layout():
    # Build is a direct child of the bar (its own full-width row);
    # Cancel and Refresh share a row div below it.
    html = _read("templates/index.html")
    body_start = html.index('id="job-body"')
    sticky_start = html.index("sticky-actions", body_start)
    job_section_end = html.index("</section>", body_start)
    bar = html[sticky_start:job_section_end]
    row = bar.index('class="sticky-actions-row"')
    assert bar.index('id="build-btn"') < row
    assert bar.index('id="cancel-job-btn"') > row
    assert bar.index('id="refresh-job-btn"') > row


def test_build_label_fits_the_bar():
    # JS must set the same full label when a job loads, or it would
    # overwrite the HTML label with the short one.
    js = _read("static/app.js")
    assert '$("build-btn").textContent = "🔨 Build .m4b (joins the queue)";' in js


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
    assert "flex-direction: column" in rule
    # Separation is a soft shadow, never a hard border.
    assert "box-shadow" in rule
    assert "border" not in rule
    # Buttons are solid targets, not cramped.
    assert re.search(r"\.sticky-actions button \{[^}]*min-height: 48px", css)
    # Cancel + Refresh share a 50/50 row; when Cancel hides, Refresh
    # stretches to fill the row instead of leaving a gap.
    assert re.search(r"\.sticky-actions-row > button \{[^}]*flex: 1 1 0", css)
    # Scroll room equal to the (now taller, two-row) bar height, so the
    # final rows can be scrolled fully clear of the stuck bar.
    assert re.search(r"#job-body \{[^}]*padding-bottom: 168px", css)
    assert re.search(r"#tab-cleanup \{[^}]*padding-bottom: 112px", css)


def test_tab_containers_have_no_border_but_file_cards_keep_theirs():
    # Cecil (2026-12-03): the border around the whole tab made the
    # page feel boxy and confined. The file/item card outlines stay.
    css = _read("static/style.css")
    m = re.search(r"section\.card \{(.*?)\}", css, re.S)
    assert m, "section.card rule missing"
    assert "border: 0" in m.group(1)
    m2 = re.search(r"li\.entry, li\.filerow, li\.jobrow \{(.*?)\}", css, re.S)
    assert m2, "file-row rule missing"
    assert "border: 1px solid" in m2.group(1)


def _label_width_px(label: str, font_px: int = 15) -> float:
    # Rough estimate: ~0.49em per ordinary glyph, one full em for the
    # icon/symbol at the front. Conservative on purpose — the
    # screenshot is the real proof; this just stops a regression to
    # a one-row bar that clips the labels.
    w = 0.0
    for ch in label:
        w += font_px if (ord(ch) > 0x2500 or ch in "🔨✕↻") else font_px * 0.49
    return w


def test_full_labels_fit_at_390px():
    # 390px viewport: main padding 12px/side, bar padding 12px/side.
    # The section's 16px/side padding does NOT shrink the bar — the
    # bar's -16px side margins cancel it exactly, so the bar spans
    # the full main width. 8px row gap, 8px button padding/side.
    inner = 390 - 2 * 12 - 2 * 12  # 342px inside the bar
    half_content = (inner - 8) / 2 - 2 * 8  # 151px per half-row button
    full_content = inner - 2 * 8  # 326px for the full-width button
    assert _label_width_px("🔨 Build .m4b (joins the queue)") < full_content
    assert _label_width_px("✕ Cancel this job") < half_content
    assert _label_width_px("↻ Refresh status") < half_content


def test_app_js_parses():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    result = subprocess.run(
        [node, "--check", os.path.join(ROOT, "static/app.js")],
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
