"""Workday CxS fetcher — covers the many companies on Workday recruiting
(NVIDIA, AMD, most utilities). Public JSON API, no auth:

  POST https://{host}/wday/cxs/{tenant}/{site}/jobs
       {"searchText": ..., "limit": 20, "offset": 0, "appliedFacets": {}}

Search results carry no descriptions; src/workday_cache.py adds those of
postings not yet scored. Boards live in config "workday_boards"; find a
company's host/tenant/site from its careers URL:
https://{tenant}.wdN.myworkdayjobs.com/{site}
"""
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from .. import health
from ..models import Job
from ..util import HEADERS, listing_key

log = logging.getLogger(__name__)

RESULTS_PER_TERM = 20

# Workday (Cloudflare) answers 429 after about eight requests to one tenant
# in a short window and clears within seconds (measured 2026-11-28). From
# 2026-11-16 every board failed on its first 429 for twelve days. A 429 now
# waits and retries, within limits that keep a blocked run short: a host
# that exhausts its retries once gets single attempts for the rest of the
# run, and so does everything once WAIT_BUDGET seconds have been slept.
BACKOFF = (8, 20)
WAIT_BUDGET = 300
_slept = 0.0
_gave_up: set[str] = set()


def request(method: str, url: str, **kw) -> requests.Response:
    """A Workday request, retried on 429. Shared by the facet fetcher, the
    liveness probe and the description fetch."""
    global _slept
    kw.setdefault("timeout", 30)
    host = url.split("/")[2]
    for wait in BACKOFF + (None,):
        resp = getattr(requests, method.lower())(url, **kw)
        if resp.status_code != 429:
            return resp
        if wait is None or host in _gave_up or _slept + wait > WAIT_BUDGET:
            break
        log.info("workday 429 from %s; waiting %ds", host, wait)
        time.sleep(wait)
        _slept += wait
    _gave_up.add(host)
    return resp


def posted_date(posted_on: str) -> str:
    """Workday states age, not a date: "Posted Today", "Posted Yesterday",
    "Posted 3 Days Ago". "Posted 30+ Days Ago" gives no date, so it stays
    blank rather than inventing one."""
    text = (posted_on or "").lower()
    if "30+" in text:
        return ""
    if "today" in text:
        days = 0
    elif "yesterday" in text:
        days = 1
    else:
        m = re.search(r"(\d+)\s+days?\s+ago", text)
        if not m:
            return ""
        days = int(m.group(1))
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def board_label(board: dict) -> str:
    """The board's source-health key. A tenant's second site (Flex's
    AXIOM_Careers beside Careers) sets "label" so the two do not share one
    key and hide each other's failures."""
    return f"workday:{board.get('label') or board['tenant']}"


FACET_CAP = 1500   # postings per facet set, a guard against a runaway board


def _job(board: dict, p: dict, company: str) -> Job:
    return Job(
        title=p.get("title", ""),
        company=company,
        location=p.get("locationsText", ""),
        url=f"https://{board['host']}/en-US/{board['site']}{p.get('externalPath', '')}",
        source="workday",
        date_posted=posted_date(p.get("postedOn", "")),
    )


def fetch_facets(board: dict, errors: list[Exception] | None = None) -> list[Job]:
    """Every posting under each of the board's facet sets, instead of the
    top 20 per search term: for an employer watched closely (Flex and its
    Axiom spin-off). Each set is {"facets": {facetParameter: [ids]},
    "company": optional name}; facet ids come from the "facets" block of
    any search response, and several parameters in one set must all match.
    A posting in several sets keeps the first set's company, so list the
    narrow sets (a spin-off's brand) first. Name a unit "Flex (Axiom)":
    the key that dedupes postings ignores the bracket, so the unit's
    postings still match ones stored as "Flex".

    A set that fails (a facet id Workday no longer knows answers 400) is
    logged, added to `errors` and skipped; the board fails only when every
    set does."""
    url = f"https://{board['host']}/wday/cxs/{board['tenant']}/{board['site']}/jobs"
    by_path: dict[str, Job] = {}
    errors = [] if errors is None else errors
    for fs in board["facet_sets"]:
        company = fs.get("company") or board["company"]
        offset, total, read = 0, None, 0
        try:
            while True:
                resp = request("POST", url, headers={**HEADERS, "Accept": "application/json"},
                                     json={"searchText": "", "limit": RESULTS_PER_TERM,
                                           "offset": offset, "appliedFacets": fs["facets"]},
                                     timeout=30)
                resp.raise_for_status()
                data = resp.json()
                page = data.get("jobPostings", [])
                read += len(page)
                for p in page:
                    by_path.setdefault(p.get("externalPath", ""), _job(board, p, company))
                if total is None:   # Workday reports the total on the first page only
                    total = data.get("total", 0)
                offset += RESULTS_PER_TERM
                if not page or offset >= total:
                    break
                if offset >= FACET_CAP:
                    log.warning("%s %s: stopped at %d of %d postings",
                                board_label(board), company, FACET_CAP, total)
                    break
                time.sleep(0.5)
            health.searched(board_label(board), company, read, total, limit=RESULTS_PER_TERM)
        except Exception as e:  # noqa: BLE001 - one stale facet must not cost the others
            log.warning("%s facet set %s failed: %s", board_label(board), fs["facets"], e)
            errors.append(e)
    if errors and len(errors) == len(board["facet_sets"]):
        raise errors[0]
    # Deduped by posting path above (a job_id carries the company, which
    # differs between sets); by job_id here, as fetch_board does.
    return list({listing_key(j): j for j in reversed(list(by_path.values()))}.values())


def fetch_board(board: dict, terms: list[str]) -> list[Job]:
    """One board on its own (facet boards, tests, ad-hoc use). The daily
    run goes through fetch(), which interleaves boards."""
    if board.get("facet_sets"):
        return fetch_facets(board)
    url = f"https://{board['host']}/wday/cxs/{board['tenant']}/{board['site']}/jobs"
    jobs: dict[tuple, Job] = {}
    for term in terms:
        resp = request("POST", url, headers={**HEADERS, "Accept": "application/json"},
                       json={"searchText": term, "limit": RESULTS_PER_TERM,
                             "offset": 0, "appliedFacets": {}}, timeout=30)
        resp.raise_for_status()
        for p in resp.json().get("jobPostings", []):
            job = _job(board, p, board["company"])
            jobs[listing_key(job)] = job
        time.sleep(1)
    return list(jobs.values())


TENANT_GAP = 6     # seconds between two requests to one tenant
RETRY_GAP = 25     # ... and before a refused search is tried again
MAX_TRIES = 3      # per search, counting the first
BLOCKED_AFTER = 12  # refusals in a row, across boards: the address is blocked


# Workday answers cloud networks with a Cloudflare bot challenge (HTTP 429,
# "Cf-Mitigated: challenge") from the first request, whatever the pacing:
# 3 of 40 boards from GitHub's runners on 2026-11-28, 6 of 40 from another
# cloud a day later, 6 of 6 from a home connection. `python -m
# src.workday_cache` therefore runs the fetch on the owner's computer and
# publishes the result; config "workday_cache_url" names it.
CACHE_MAX_AGE_HOURS = 48
CACHE_LATE_HOURS = 20    # the run follows the fetch by minutes, so one missed night is about 24.5 h
_cache: dict = {}


def _load_cache(config: dict) -> tuple[dict, list[Job]] | None:
    """The published fetch and its postings, or None when there is none to
    use: not configured, unreachable, malformed, or older than
    CACHE_MAX_AGE_HOURS. An unusable cache is recorded as a failed source
    so the digest shows it. Boards no longer in `workday_boards`, and
    postings of a host no longer in it, are left out."""
    url = config.get("workday_cache_url")
    if not url:
        return None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        age = datetime.now(timezone.utc) - datetime.fromisoformat(data["fetched_at"])
        if age > timedelta(hours=CACHE_MAX_AGE_HOURS):
            raise RuntimeError(f"stale: fetched {data['fetched_at'][:16]}")
        if age < timedelta(hours=-1):
            raise ValueError(f"dated in the future: {data['fetched_at'][:16]}")
        configured = config.get("workday_boards", [])
        labels = {board_label(b) for b in configured}
        hosts = {b["host"] for b in configured}
        fields = Job.__dataclass_fields__
        jobs = []
        for d in data["jobs"]:
            job = Job(**{k: v for k, v in d.items() if k in fields})
            if not all(isinstance(getattr(job, k), str) for k in fields if k != "priority"):
                raise ValueError("malformed posting")
            if "/".join(job.url.split("/")[2:3]) in hosts:
                jobs.append(job)
        boards = {}
        for label, e in data["boards"].items():
            if label in labels:
                boards[label] = {"ok": bool(e.get("ok")), "count": int(e.get("count") or 0),
                                 "error": e.get("error"), "tried": int(e.get("tried") or 1),
                                 "failed": int(e["failed"]) if "failed" in e else None,
                                 "coverage": {k: int(e[k]) for k in health.COVERAGE if k in e}}
        if not all(isinstance(v, bool) for v in data["alive"].values()):
            raise ValueError("malformed liveness verdicts")
        data["boards"] = boards
        data["age_hours"] = age.total_seconds() / 3600
        return data, jobs
    except Exception as e:  # noqa: BLE001 - fall back to asking Workday directly
        log.warning("SOURCE FAILURE workday-cache: %s", e)
        health.record("workday-cache", ok=False, error=e)
        return None


def cache_loaded() -> bool:
    return bool(_cache)


def cache_time() -> datetime | None:
    """When the loaded cache was fetched, or None without one."""
    return datetime.fromisoformat(_cache["fetched_at"]) if _cache.get("fetched_at") else None


def cached_alive(url: str) -> bool | None:
    """The cache's liveness verdict for a posting URL: True, False, or None
    when it holds none."""
    return _cache.get("alive", {}).get(url)


def fetch(config: dict) -> list[Job]:
    """The published cache when it is usable, else a direct fetch."""
    loaded = _load_cache(config)
    if loaded is None:
        return fetch_direct(config)
    data, jobs = loaded
    _cache.clear()
    _cache.update(data)
    for label, entry in data["boards"].items():
        health.record(label, **entry)
    for board in config.get("workday_boards", []):
        # A board added since the cache was built was not searched: say so.
        if board_label(board) not in data["boards"]:
            health.record(board_label(board), ok=False, error="not in the Workday cache")
    if data["age_hours"] > CACHE_LATE_HOURS:
        # Still used, but a day's fetch is missing: the digest must say so.
        health.record("workday-cache", ok=False, count=len(jobs),
                      error=f"last fetched {data['age_hours']:.0f}h ago; the daily fetch did not publish")
    else:
        health.record("workday-cache", ok=True, count=len(jobs))
    log.info("workday: %d postings from the cache fetched %s", len(jobs), data["fetched_at"][:16])
    return jobs


def fetch_direct(config: dict) -> list[Job]:
    """Every board's searches, interleaved: term 1 on each board, then term
    2 on each, so a tenant sees one request per pass instead of a burst of
    seven (the burst is what Workday answers with 429). A refused search
    goes to the back of the queue with a longer gap. A board whose search
    fails outright is dropped for the run, and once BLOCKED_AFTER searches
    in a row are refused nothing is retried, so a blocked run stays short
    and sends no more traffic than the old one did."""
    boards = config.get("workday_boards", [])
    plain = [(i, b) for i, b in enumerate(boards) if not b.get("facet_sets")]
    terms_of = {i: b.get("terms") or config["search_terms"] for i, b in plain}
    found: dict[int, dict[tuple, Job]] = {i: {} for i, _ in plain}
    done: dict[int, int] = {i: 0 for i, _ in plain}       # searches answered
    errors: dict[int, Exception] = {}
    queue: list[tuple[int, str, int]] = []
    for n in range(max((len(t) for t in terms_of.values()), default=0)):
        queue += [(i, terms_of[i][n], 1) for i, _ in plain if n < len(terms_of[i])]
    next_ok: dict[str, float] = {}
    refused_run = 0
    while queue:
        i, term, tries = queue.pop(0)
        board = boards[i]
        if i in errors and not isinstance(errors[i], _Refused):
            continue                      # the board is down: no more searches
        wait = next_ok.get(board["host"], 0) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        next_ok[board["host"]] = time.monotonic() + TENANT_GAP
        try:
            resp = requests.post(
                f"https://{board['host']}/wday/cxs/{board['tenant']}/{board['site']}/jobs",
                headers={**HEADERS, "Accept": "application/json"}, timeout=30,
                json={"searchText": term, "limit": RESULTS_PER_TERM,
                      "offset": 0, "appliedFacets": {}})
            if resp.status_code == 429:
                refused_run += 1
                errors[i] = _Refused("429 Too Many Requests")
                if tries < MAX_TRIES and refused_run < BLOCKED_AFTER:
                    next_ok[board["host"]] = time.monotonic() + RETRY_GAP
                    queue.append((i, term, tries + 1))
                continue
            resp.raise_for_status()
            refused_run = 0
            done[i] += 1
            data = resp.json()
            page = data.get("jobPostings", [])
            health.searched(board_label(board), term, len(page), data.get("total"),
                            limit=RESULTS_PER_TERM)
            for p in page:
                job = _job(board, p, board["company"])
                found[i][listing_key(job)] = job
        except Exception as e:  # noqa: BLE001 - per-source isolation by design
            errors[i] = e
    out: list[Job] = []
    for i, board in enumerate(boards):
        label = board_label(board)
        try:
            if board.get("facet_sets"):
                set_errors: list[Exception] = []
                got = fetch_facets(board, set_errors)
                tried, missed, error = len(board["facet_sets"]), len(set_errors), next(iter(set_errors), None)
            else:
                # Healthy when most of its searches were answered: fewer
                # is an outage, and must show as one.
                if done[i] * 2 < len(terms_of[i]):
                    raise errors.get(i) or RuntimeError("no searches ran")
                got = list(found[i].values())
                tried = len(terms_of[i])
                missed = tried - done[i]
                error = errors.get(i) if missed else None
                if done[i] < len(terms_of[i]):
                    log.warning("%s: %d of %d searches answered (%s)", label, done[i],
                                len(terms_of[i]), errors.get(i))
            out.extend(got)
            log.info("%s: %d postings", label, len(got))
            health.record(label, ok=True, count=len(got), error=error, tried=tried, failed=missed)
        except Exception as e:  # noqa: BLE001 - per-source isolation by design
            log.warning("SOURCE FAILURE %s: %s", label, e)
            health.record(label, ok=False, error=e)
    return out


class _Refused(Exception):
    """A 429: the board may still answer later searches."""
