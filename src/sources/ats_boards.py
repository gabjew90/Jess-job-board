"""ATS board fetchers: Greenhouse, Lever, Ashby, Rippling public JSON APIs.

The most reliable source type — documented-ish endpoints that never block.
Boards are listed in config.json "ats_boards"; each entry fetches the
company's FULL posting list and relies on the keyword filter to trim.

Finding a company's slug: check their careers page URL or probe
  https://boards-api.greenhouse.io/v1/boards/<slug>/jobs
    (EU boards too; "region": "eu" only sets the host of links built here)
  https://api.lever.co/v0/postings/<slug>?mode=json
  https://api.ashbyhq.com/posting-api/job-board/<slug>
  https://api.rippling.com/platform/api/ats/v1/board/<slug>/jobs
"""
import logging
import time
from datetime import datetime, timezone

import requests

from .. import health
from ..models import Job
from ..util import HEADERS, extract_pay, infer_work_mode, strip_html

log = logging.getLogger(__name__)


# Greenhouse shows EU-data-residency boards at job-boards.eu.greenhouse.io,
# but one API serves every board: boards-api.eu.greenhouse.io does not exist
# (no DNS record; it failed every run from 2026-11-29 to 2026-12-03), and
# boards-api.greenhouse.io answers for an EU board with EU posting links.
# Config "region": "eu" only picks the board host for the links built here
# (embedded boards, or a posting with no link); the API's own links are kept.
GREENHOUSE_API = "boards-api.greenhouse.io"
GREENHOUSE_BOARD_HOSTS = {
    "": "job-boards.greenhouse.io",
    "eu": "job-boards.eu.greenhouse.io",
}


def fetch_greenhouse(board: str, company: str, region: str = "") -> list[Job]:
    board_host = GREENHOUSE_BOARD_HOSTS[region]
    resp = requests.get(
        f"https://{GREENHOUSE_API}/v1/boards/{board}/jobs",
        params={"content": "true"}, headers=HEADERS, timeout=30,
    )
    resp.raise_for_status()
    jobs = []
    for j in resp.json().get("jobs") or []:
        desc = strip_html(j.get("content", ""))
        title = j.get("title", "")
        location = (j.get("location") or {}).get("name", "")
        # Companies that EMBED the board publish an absolute_url like
        # "https://acme.com/careers/?gh_jid=123", which lands on the careers
        # index rather than the posting. The canonical board URL deep links.
        url = j.get("absolute_url", "")
        if "gh_jid=" in url or not url:
            url = f"https://{board_host}/{board}/jobs/{j.get('id')}"
        jobs.append(Job(
            title=title,
            company=company,
            location=location,
            url=url,
            source="greenhouse",
            description=desc,
            date_posted=(j.get("updated_at") or "")[:10],
            pay=extract_pay(desc),
            work_mode=infer_work_mode(title, location, desc),
        ))
    return jobs


def fetch_lever(board: str, company: str) -> list[Job]:
    resp = requests.get(
        f"https://api.lever.co/v0/postings/{board}",
        params={"mode": "json"}, headers=HEADERS, timeout=30,
    )
    resp.raise_for_status()
    jobs = []
    for j in resp.json() or []:
        desc = strip_html(j.get("descriptionPlain") or j.get("description", ""))
        title = j.get("text", "")
        location = (j.get("categories") or {}).get("location", "")
        rng = j.get("salaryRange") or {}
        if rng.get("min") and rng.get("max"):
            unit = "yr" if "year" in str(rng.get("interval", "")) else "hr"
            pay = f"${rng['min']:,.0f}–${rng['max']:,.0f}/{unit}"
        else:
            pay = extract_pay(desc)
        created = j.get("createdAt")
        jobs.append(Job(
            title=title,
            company=company,
            location=location,
            url=j.get("hostedUrl", ""),
            source="lever",
            description=desc,
            date_posted=datetime.fromtimestamp(created / 1000, tz=timezone.utc).strftime("%Y-%m-%d") if created else "",
            pay=pay,
            work_mode=j.get("workplaceType") or infer_work_mode(title, location, desc),
        ))
    return jobs


def fetch_ashby(board: str, company: str) -> list[Job]:
    resp = requests.get(
        f"https://api.ashbyhq.com/posting-api/job-board/{board}",
        params={"includeCompensation": "true"}, headers=HEADERS, timeout=30,
    )
    resp.raise_for_status()
    jobs = []
    for j in resp.json().get("jobs") or []:
        desc = strip_html(j.get("descriptionPlain") or j.get("descriptionHtml", ""))
        title = j.get("title", "")
        location = j.get("location", "")
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        jobs.append(Job(
            title=title,
            company=company,
            location=location,
            url=j.get("jobUrl", ""),
            source="ashby",
            description=desc,
            date_posted=(j.get("publishedAt") or "")[:10],
            pay=comp.replace("•", "·") or extract_pay(desc),
            work_mode="remote" if j.get("isRemote") else infer_work_mode(title, location, desc),
        ))
    return jobs


RIPPLING_API = "https://api.rippling.com/platform/api/ats/v1/board/{board}/jobs"
RIPPLING_DETAIL_TIMEOUT = 10
RIPPLING_MAX_STREAK = 3   # detail failures in a row that fail the board


def fetch_rippling(board: str, company: str) -> list[Job]:
    """Rippling ATS boards (ats.rippling.com/<slug>/jobs). The list carries
    title, department, location and link only; each posting's text and
    date come from its detail endpoint. A detail that fails to load keeps
    the posting with an empty description: the list alone decides what is
    open, and dropping it would close a live posting. Several failures in
    a row fail the whole board (see below)."""
    resp = requests.get(RIPPLING_API.format(board=board), headers=HEADERS, timeout=30)
    resp.raise_for_status()
    listing = resp.json()
    if not isinstance(listing, list):
        # A full-list board: a silent empty answer would close every posting.
        raise ValueError("rippling: job list is not an array")
    jobs = []
    failed = streak = 0
    for j in listing:
        uuid, title = j.get("uuid"), (j.get("name") or "").strip()
        if not uuid or not title:
            continue
        location = (j.get("workLocation") or {}).get("label", "")
        desc, posted = "", ""
        time.sleep(0.3)
        try:
            d = requests.get(f"{RIPPLING_API.format(board=board)}/{uuid}",
                             headers=HEADERS, timeout=RIPPLING_DETAIL_TIMEOUT)
            d.raise_for_status()
            detail = d.json()
            desc = strip_html((detail.get("description") or {}).get("role", ""))
            posted = (detail.get("createdOn") or "")[:10]
            streak = 0
        except Exception as e:  # noqa: BLE001 - one bad detail keeps the posting
            failed += 1
            streak += 1
            log.info("rippling %s: no detail for %s: %s", board, uuid, e)
            # New postings are screened and scored once, on their first
            # text. A detail endpoint that is down would have them judged
            # on the title alone for good, and a hung one stalls the run.
            # Fail the board instead: nothing new is stored and, with the
            # provider unhealthy, nothing tracked is closed this run.
            if streak >= RIPPLING_MAX_STREAK:
                raise RuntimeError(f"rippling: {streak} detail calls failed in a row") from e
        jobs.append(Job(
            title=title,
            company=company,
            location=location,
            url=j.get("url") or f"https://ats.rippling.com/{board}/jobs/{uuid}",
            source="rippling",
            description=desc,
            date_posted=posted,
            pay=extract_pay(desc),
            work_mode=infer_work_mode(title, location, desc),
        ))
    if failed:
        log.warning("rippling %s: %d of %d posting details did not load",
                    board, failed, len(jobs))
    return jobs


def _flatten(value) -> str:
    """API text fields arrive as str OR list of bullets; str() on a list
    would inject Python repr (brackets, quotes) into descriptions."""
    if isinstance(value, (list, tuple)):
        return " ".join(_flatten(v) for v in value)
    return str(value or "")


def fetch_edged(board: str, company: str) -> list[Job]:
    """Edged/Endeavour/ThermalWorks aggregate API (jobs-central). Origin-
    gated: send the careers page's Origin/Referer. Company comes from each
    job, not the config entry. Rich fields incl. salary and full text.

    `board` selects the company filter the API supports (use "all" for the
    whole feed) so multiple entries can't silently refetch the same rows.
    """
    jobs = []
    page = 1
    while True:
        params = {"per_page": 100, "page": page}
        if board and board not in ("all", "jobs-central"):
            params["company"] = board
        resp = requests.get(
            "https://jobs-central.laravel.cloud/api/v1/jobs",
            params=params,
            headers={**HEADERS, "Accept": "application/json",
                     "Referer": "https://edged.us/careers",
                     "Origin": "https://edged.us"},
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        for j in payload.get("data", []):
            if j.get("isActive") is False:
                continue
            # `requirements`/`benefits` on this feed carry EEO and benefits
            # boilerplate, not role content; `description` is comprehensive.
            desc = strip_html(_flatten(j.get("description"))
                              or _flatten(j.get("summary")))
            title = j.get("title", "")
            location = j.get("location", "")
            lo, hi = j.get("salaryMin"), j.get("salaryMax")
            if lo and hi:
                unit = "hr" if float(hi) < 2000 else "yr"
                cur = "" if (j.get("currency") or "USD") == "USD" else f" {j['currency']}"
                pay = f"${float(lo):,.0f}–${float(hi):,.0f}/{unit}{cur}"
            else:
                pay = extract_pay(desc)
            jobs.append(Job(
                title=title,
                company=j.get("company") or company,
                location=location,
                url=j.get("externalUrl") or "https://edged.us/careers",
                source="edged",
                description=desc,
                date_posted=(j.get("postedDate") or "")[:10],
                pay=pay,
                work_mode=infer_work_mode(title, location, desc),
            ))
        pages = (payload.get("pagination") or {}).get("last_page", 1)
        if page >= pages:
            break
        page += 1
        time.sleep(0.5)
    return jobs


PROVIDERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "edged": fetch_edged,
    "rippling": fetch_rippling,
}


def fetch(config: dict) -> list[Job]:
    jobs: list[Job] = []
    for entry in config.get("ats_boards", []):
        provider, board, company = entry["provider"], entry["board"], entry["company"]
        opts = {}
        if entry.get("region"):
            region = str(entry["region"]).lower()
            # Only Greenhouse takes a region. A bad one is a config error,
            # not an outage: skip the board without a health record, since
            # a failed board stops expiry for every board of its provider.
            if provider != "greenhouse" or region not in GREENHOUSE_BOARD_HOSTS:
                log.warning("CONFIG ERROR %s / %s: unknown region %r; board skipped",
                            provider, board, entry["region"])
                continue
            opts = {"region": region}
        try:
            got = PROVIDERS[provider](board, company, **opts)
            jobs.extend(got)
            log.info("%s / %s: %d postings", provider, board, len(got))
            health.record(f"{provider}:{board}", ok=True, count=len(got))
        except Exception as e:  # noqa: BLE001 - per-source isolation by design
            log.warning("SOURCE FAILURE %s / %s: %s", provider, board, e)
            health.record(f"{provider}:{board}", ok=False, error=e)
        time.sleep(1)
    return jobs
