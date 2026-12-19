"""SAP SuccessFactors career-site fetcher (PG&E, NextEra, and most large
utilities). These sites are server-rendered ("Career Site Builder"):

  GET {base}/search/?q={term}&startrow=0

returns HTML rows with anchors class="jobTitle-link" (href /job/<slug>/<id>/)
plus jobLocation/jobDate spans in row order. No descriptions in search
results — filtering is title-based. Boards live in config
"successfactors_boards": [{"base": ..., "company": ...}].
"""
import html
import logging
import re
import time

import requests

from .. import health
from ..models import Job
from ..util import HEADERS, extract_pay, infer_work_mode, listing_key, strip_html
from .searches import each_term

log = logging.getLogger(__name__)

_desc_cache: dict = {}


# An element carrying the posting, not <meta itemprop="description"> in <head>.
DESC_START = re.compile(r'<(?!meta\b)[a-z][\w-]*[^>]*?(?:itemprop="description"|class="jobdescription")', re.I)
DESC_END = ('id="similar', 'class="social', 'class="jobShare"', '</main>')


def page_description(html: str) -> str:
    """The posting body from a CSB job page. PG&E's pages mark it
    itemprop="description" / class="jobdescription" (lowercase); the old
    'jobDescription' pattern stopped matching, and the fallback kept the
    page's first 6,000 characters (cookie banner and scripts), so scoring
    saw no description and the pay range further down was cut off."""
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    m = DESC_START.search(html)
    if not m:
        # No posting block (seen on PG&E pages for closed postings): the
        # page is site chrome only, and scoring on it is worse than on the
        # title alone.
        return ""
    seg = html[html.find(">", m.end()) + 1:]  # past the opening tag's attributes
    # Cut at the start of the tag carrying the end marker ('</main>' is
    # itself a tag start; attribute markers sit inside one).
    ends = []
    for e in DESC_END:
        i = seg.find(e)
        if i >= 0:
            ends.append(i if e.startswith("<") else max(seg.rfind("<", 0, i), 0))
    return strip_html(seg[:min(ends) if ends else 40000])[:12000]


def _description(url: str) -> str:
    """Search tiles carry no description; fetch the job page once per run.
    Without this, utility roles are scored on title alone — and PG&E is a
    primary target employer."""
    if url not in _desc_cache:
        try:
            time.sleep(0.3)
            html = requests.get(url, headers=HEADERS, timeout=25).text
            _desc_cache[url] = page_description(html)
        except Exception as e:  # noqa: BLE001
            log.debug("successfactors description fetch failed for %s: %s", url, e)
            _desc_cache[url] = ""
    return _desc_cache[url]


def backfill_pay(seen: dict, limit: int = 40, tries: int = 3) -> int:
    """Read pay from the posting page for open SuccessFactors records whose
    stored pay is missing or a single figure. The board search returns a
    limited slice per term, so most open postings are not re-fetched on a
    given day and keep pay read under an older parser. Plain page requests,
    no model calls, at most `limit` per run; pages this run already fetched
    are read from the cache. A page that fails to load or shows no posting
    gets `tries` attempts across runs, least-tried first, so failures
    cannot crowd out the rest; five failures in a row end the run's pass
    (a board blocking requests)."""
    from ..state import has_range, suppressed
    todo = [r for r in seen.values()
            if r.get("source") == "successfactors" and r.get("active", True)
            and not (suppressed(r) or r.get("lowscore"))
            and r.get("url") and not r.get("pay_checked") and not has_range(r.get("pay"))]
    todo.sort(key=lambda r: r.get("pay_tries", 0))
    filled = read = streak = 0
    for rec in todo[:limit]:
        desc = _desc_cache.get(rec["url"])
        if desc is None:
            try:
                time.sleep(0.3)
                resp = requests.get(rec["url"], headers=HEADERS, timeout=12)
                resp.raise_for_status()
                desc = page_description(resp.text)
            except Exception as e:  # noqa: BLE001
                log.debug("pay backfill fetch failed for %s: %s", rec["url"], e)
                desc = ""
        if not desc:  # failed load, or a page with no posting block
            rec["pay_tries"] = rec.get("pay_tries", 0) + 1
            rec["pay_checked"] = rec["pay_tries"] >= tries
            streak += 1
            if streak >= 5:
                log.info("successfactors pay backfill: 5 failures in a row, stopping")
                break
            continue
        streak = 0
        read += 1
        rec["pay_checked"] = True  # the posting was read; one look is enough
        pay = extract_pay(desc)
        if pay and (not rec.get("pay") or (has_range(pay) and not has_range(rec["pay"]))):
            rec["pay"] = pay
            filled += 1
    if todo:
        log.info("successfactors pay backfill: %d postings read, pay filled or improved on %d",
                 read, filled)
    return filled


ROW_RE = re.compile(r'<tr[^>]*class="data-row[^"]*"[^>]*>(.*?)</tr>', re.S)
TILE_RE = re.compile(
    r'<a[^>]*class="jobTitle-link"[^>]*href="([^"]+)"[^>]*>\s*([^<]+)', re.S)
LOC_RE = re.compile(r'class="jobLocation"[^>]*>\s*([^<]+)', re.S)
DATE_RE = re.compile(r'class="jobDate[^"]*"[^>]*>\s*([^<]+)', re.S)


# "Results <b>1 – 25</b> of <b>103</b>"
TOTAL_RE = re.compile(r'class="paginationLabel"[^>]*>(?:(?!</span>).)*?<b>[^<]*</b>[^<]*<b>([\d.,\s]+)</b>', re.S)
PAGE = 25


def _first(pattern: re.Pattern, text: str) -> str:
    return next((x.strip() for x in pattern.findall(text) if x.strip()), "")


def parse_rows(page: str) -> list[tuple[str, str, str, str]]:
    """(href, title, location, date) for each result row of a search page.

    Read row by row. The page repeats the location (a phone and a desktop
    copy) and has a jobLocation span in the table header, so pairing the
    page's Nth title with its Nth location gave every posting another
    row's location: the first none, the second the first's, and so on
    (found 2026-12-14)."""
    rows = []
    for body in ROW_RE.findall(page):
        tile = TILE_RE.search(body)
        if tile:
            rows.append((html.unescape(tile.group(1)), html.unescape(tile.group(2)).strip(),
                         html.unescape(_first(LOC_RE, body)), _first(DATE_RE, body)))
    if (TILE_RE.search(page) and not rows) or (rows and not any(r[2] for r in rows)):
        # Postings but no result rows, or rows with no location at all: the
        # markup changed. Fail the board, so source health shows it, sooner
        # than store postings with no location or another posting's.
        raise ValueError("search page layout changed: no result rows, or none with a location")
    return rows


def label(board: dict) -> str:
    return f"successfactors:{board['company']}"


def fetch_board(board: dict, terms: list[str]) -> list[Job]:
    jobs: dict[tuple, Job] = {}

    def search(term: str) -> None:
        resp = requests.get(f"{board['base']}/search/",
                            params={"q": term, "sortColumn": "referencedate",
                                    "sortDirection": "desc"},
                            headers=HEADERS, timeout=30)
        resp.raise_for_status()
        rows = parse_rows(resp.text)
        total = TOTAL_RE.search(resp.text)
        for href, title, location, posted in rows:
            url = board["base"] + href.split("?")[0]
            desc = _description(url)
            job = Job(
                title=title,
                company=board["company"],
                location=location,
                url=url,
                source="successfactors",
                description=desc,
                date_posted=_iso(posted) if posted else "",
                pay=extract_pay(desc),
                work_mode=infer_work_mode(title, location, desc),
            )
            jobs[listing_key(job)] = job
        health.searched(label(board), term, len(rows),
                        int(re.sub(r"\D", "", total.group(1)) or 0) if total else None, limit=PAGE)
        time.sleep(1)

    each_term(label(board), terms, search, jobs)
    return list(jobs.values())


def _iso(text: str) -> str:
    from datetime import datetime
    for fmt in ("%b %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text.strip()


def fetch(config: dict) -> list[Job]:
    out: list[Job] = []
    for board in config.get("successfactors_boards", []):
        name = label(board)
        try:
            got = fetch_board(board, board.get("terms") or config["search_terms"])
            out.extend(got)
            log.info("%s: %d postings", name, len(got))
            health.finished(name, len(got))
        except Exception as e:  # noqa: BLE001 - per-source isolation by design
            log.warning("SOURCE FAILURE %s: %s", name, e)
            health.record(name, ok=False, error=e)
    return out
