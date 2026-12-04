"""Tab order — the nav follows the order a book moves through the
process: pick it (Browse) → check/fix it (Current book) → build it
(Queue) → approve it if held (Health check) → fix books already
in Plex (Batch update) → delete the originals (Cleanup) →
history (Jobs) → diagnostics (Logs) → setup (Settings).
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_nav_follows_the_book_journey():
    html = open(os.path.join(ROOT, "templates", "index.html")).read()
    nav = html.split('<nav class="tabs"')[1].split("</nav>")[0]
    order = re.findall(r'data-tab="([^"]+)"', nav)
    assert order == ["browse", "job", "queue", "review", "batch",
                     "cleanup", "jobs", "logs", "settings"], order
