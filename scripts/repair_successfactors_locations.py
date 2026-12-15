"""One-off: give open SuccessFactors records (PG&E, NextEra) their own
location. Until 2026-12-14 the fetcher paired the search page's Nth title
with its Nth location span, and the page has a header span plus two per
row, so each posting was stored with another row's location: a different
one each time the row moved, all collected in `locations`. Titles and links
kept "&amp;".

The fetcher only returns the newest postings per phrase, so older open
records never come back to be corrected. This looks each one up: search
the board for the record's title, find the row with its posting id, and
rewrite title, link, location and locations from that row. The date is
filled only when the record has none: both boards re-date open postings
about every four weeks, so the row's date would make an old posting look
new. A record whose posting is not listed is left alone (expiry closes
those). Scores are not touched.

Left as they are: closed and low-score records (not looked up), and the
other cities of a record that stands for several same-title postings
(`locations` becomes the linked posting's own; later fetches add the
others back as they are listed).

Run from the repo root on a fresh main, with no daily run in progress
(a run's push retry keeps its own older copy of the state file), then
commit and push state/seen_jobs.json at once. If any search can't be read
nothing is saved and the exit code is 1.

    python -m scripts.repair_successfactors_locations [--dry-run]
"""
import html
import logging
import sys
import time
from collections import Counter
from urllib.parse import urlparse

import requests

from src import state as state_mod
from src.expiry import SF_REQ_ID
from src.sources.successfactors import _iso, parse_rows
from src.util import HEADERS

log = logging.getLogger("sf-locations")
MAX_PAGES = 20


def find_row(url: str, title: str):
    """The board's own row for this posting: (href, title, location, date),
    or None when the search for its title does not list it. Raises
    LookupError when a search can't be read, which is not the same thing."""
    m = SF_REQ_ID.search(urlparse(url).path)
    if not m or not title.strip():
        return None
    seen: set[str] = set()
    start = 0
    for _ in range(MAX_PAGES):
        try:
            resp = requests.get(f"https://{urlparse(url).netloc}/search/",
                                params={"q": title, "startrow": start}, headers=HEADERS, timeout=20)
            if resp.status_code != 200:
                raise LookupError(f"HTTP {resp.status_code}")
            rows = parse_rows(resp.text)
        except (requests.RequestException, ValueError) as e:
            raise LookupError(str(e)) from e
        hrefs = {r[0] for r in rows}
        for row in rows:
            if row[0].split("?")[0].rstrip("/").split("/")[-1] == m.group(1):
                return row
        if not hrefs or hrefs <= seen:      # no results, or past the last page
            return None
        seen |= hrefs
        start += len(rows)
        time.sleep(0.3)
    raise LookupError(f"no answer within {MAX_PAGES} pages")


def repair(seen: dict) -> dict:
    counts: Counter = Counter()
    for rec in seen.values():
        if not isinstance(rec, dict) or rec.get("source") != "successfactors" or not rec.get("active", True):
            continue
        try:
            row = find_row(html.unescape(rec.get("url", "")), html.unescape(rec.get("title", "")))
        except LookupError as e:
            log.warning("could not read the search for %r: %s", rec.get("title"), e)
            counts["unreadable"] += 1
            continue
        finally:
            time.sleep(0.3)
        if row is None:
            counts["not listed"] += 1
            continue
        href, title, location, posted = row
        parts = urlparse(rec["url"])
        new = {"title": title, "url": f"{parts.scheme}://{parts.netloc}{href.split('?')[0]}"}
        if location:
            new.update(location=location, locations=[location])
        if posted and not rec.get("date_posted"):
            new["date_posted"] = _iso(posted)
        if any(rec.get(k) != v for k, v in new.items()):
            log.info("%s | %s -> %s", title[:50], rec.get("location") or "(none)", location or "(none)")
            rec.update(new)
            counts["fixed"] += 1
        else:
            counts["already right"] += 1
    return dict(counts)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    seen = state_mod.load()
    counts = repair(seen)
    log.info("open SuccessFactors records: %s", counts)
    if counts.get("unreadable"):
        log.error("some searches could not be read; nothing saved")
        return 1
    if "--dry-run" not in sys.argv:
        state_mod.save(seen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
