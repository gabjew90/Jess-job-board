"""Mark tracked postings as closed so the dashboard doesn't link to dead jobs.

A posting closes only when its source says it is gone, twice, on different
days (CONFIRM_HOURS): one bad answer must not close a live role. Never on a timer: the
30-day age-out this replaced had closed 472 Indeed postings of which two
thirds were still open, while a fifth of the "active" ones had expired.

Two tiers, by how each source can be checked:

1. Full-list sources (greenhouse/lever/ashby/rippling boards; radancy/hibob/adp/
   breezy careers sites; the Edged feed): every run fetches the employer's
   FULL posting list, so a tracked posting missing from the snapshot, by
   the board's posting id as well as by title, is gone. Exact and free.
   Nothing on a board that failed to fetch counts as missing, and a board
   that lists nothing or lost most of its postings at once must stay that
   way for a week (DOUBTFUL_HOURS).
2. Keyword-search sources are probed one posting at a time:
   - indeed: the mobile GraphQL API answers jobData(jobKeys) for 500 keys
     per call with an `expired` flag; a key it no longer knows is gone.
     An Indeed copy whose apply link is a Workday, Amazon or SuccessFactors
     portal page also closes when that page says the posting is gone.
   - workday: the CxS job endpoint is 200 for a live posting, 404 for a
     removed one. Some tenants answer a removed posting with 403 S22; then
     the site's own search for the requisition ID decides.
   - successfactors: a removed posting redirects to /errorpage/, or keeps
     the job-details page shell with no posting on it and drops out of the
     site's own search.
   - amazon: the job page is 404 once removed.
   - smartrecruiters: the public postings API is 404 once removed.
   - jibe: the site's own search by req_id returns the posting or nothing.
   - eightfold: the position API is 404 once removed.
   - paradox, phenom: the job page is 404 or 410 once removed.
   - oracle: the requisition-details API returns no item once removed.
   - icims, avature: the job page closes on a 404 or 410, a redirect away
     from the posting, or a "no longer available" notice (a removed
     posting's page was not yet seen live, 2026-12-19).
   - microsoft: the careers SPA serves expired jobs with HTTP 200, but the
     pcsx search API indexes only open positions, so searching for the
     display ID is exact.
   - google-careers: dead postings return a generic 200 page; a live one
     embeds the title.
   A probe closes a posting only on a definitive signal; a network error,
   a 5xx or an unexpected page leaves it open. A source whose probe
   reports most of its postings dead in one run is assumed broken and
   closes nothing that run. Sources without a probe stay open and are
   listed in the log.

Closed records stay in state for dedupe; they never re-alert.
"""
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

from . import health
from .models import Job
from .sources import hyperscalers, successfactors
from .sources.workday import cache_loaded as workday_cache_loaded
from .sources.workday import cache_time as workday_cache_time
from .sources.workday import cached_alive as workday_cached_alive
from .sources.workday import request as workday_request
from .util import AGGREGATOR_SOURCES, HEADERS, Opening, company_key, group_key

log = logging.getLogger(__name__)

# Sources whose fetchers return the complete posting list every run.
ATS_PROVIDERS = ("greenhouse", "lever", "ashby", "radancy", "hibob", "adp", "page",
                 "breezy", "edged", "paylocity", "rippling")
MS_JOB_API = "https://apply.careers.microsoft.com/api/apply/v2/jobs/{pid}"
MS_SEARCH_API = "https://apply.careers.microsoft.com/api/pcsx/search"
INDEED_API = "https://apis.indeed.com/graphql"
INDEED_BATCH = 500
INDEED_QUERY = ("query JobKeys($keys: [ID!]!) { jobData(input: {jobKeys: $keys})"
                " { results { job { key expired } } } }")
WORKDAY_URL = re.compile(r"https://([^.]+)\.(wd\d+)\.myworkdayjobs\.com/"
                         r"(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/job/(.+)$")
WORKDAY_REQ = re.compile(r"_([A-Za-z0-9-]+?)(?:-\d)?$")   # ..._WD229281-1 -> WD229281
INDEED_KEY = re.compile(r"[?&]jk=([0-9a-f]{16})")
SF_TITLE_FIELD = 'data-careersite-propertyid="title"'
SF_DETAILS_TITLE = re.compile(r"<title>[^<]*Job Details \|", re.I)
SF_JOB_LINK = re.compile(r'href="/job/[^"]*?/(\d{6,})/"')
SF_REQ_ID = re.compile(r"/(\d{6,})/?$")
SF_LEGACY_GONE = "This job cannot be viewed at this time"
# A probe that finds more than this share of a source dead in one run is
# treated as broken (site change, block) and closes nothing for that source.
SUSPECT_DEAD_SHARE = 0.5
SUSPECT_MIN = 20
SUSPECT_NEWLY = 3   # ... with at least this many of them found gone just now
# A posting closes once it has been found gone twice, this far apart: two
# runs of one day sit a few hours apart, two days' runs 18 or more.
CONFIRM_HOURS = 12
# ... or this far apart when the whole board looks wrong: it lists nothing,
# or at least BOARD_SUSPECT_MIN and most of its tracked postings vanished.
DOUBTFUL_HOURS = 7 * 24
BOARD_SUSPECT_MIN = 5
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _close(rec: dict) -> None:
    rec["active"] = False
    rec["closed"] = _today()
    _seen_again(rec)
    rec.pop("reopened_at", None)


def _confirmed(rec: dict, check: str, observed: datetime, hours: int) -> bool:
    """Record that `check` (a key of probe_dead, or the board's provider)
    found a posting gone at `observed`; True once the same check also said
    so at least `hours` earlier, and has not seen it in between. One bad
    answer must not close a live role. A longer wait once set stays."""
    if rec.get("missing_source") != check:
        _seen_again(rec)
    since = rec.setdefault("missing_since", observed.strftime(STAMP))
    rec["missing_source"] = check
    rec["missing_hours"] = max(hours, rec.get("missing_hours", 0))
    first = datetime.strptime(since, STAMP).replace(tzinfo=timezone.utc)
    return observed - first >= timedelta(hours=rec["missing_hours"])


def _seen_again(rec: dict) -> None:
    for k in ("missing_since", "missing_source", "missing_hours"):
        rec.pop(k, None)


def _mostly_gone(newly: int, pending: int, total: int, floor: int) -> bool:
    """Whether a source lost too many postings at once to be believed. The
    share is of those not already waiting for a second look, so a few
    ordinary closures a day do not add up to an alarm. The waiting ones do
    count toward the floor, so a fault that spreads over two days does not
    slip under it."""
    return (newly >= SUSPECT_NEWLY and newly + pending >= floor
            and newly / (total - pending) > SUSPECT_DEAD_SHARE)


def _ats_boards(config: dict) -> dict[tuple[str, str], list[str]]:
    """{(provider, company key): source-health labels} of the configured
    full-list boards."""
    out: dict[tuple[str, str], list[str]] = {}
    for e in config.get("ats_boards", []):
        out.setdefault((e["provider"], company_key(e["company"])), []).append(
            f"{e['provider']}:{e['board']}")
    for e in config.get("career_sites", []):
        if e["provider"] in ATS_PROVIDERS:
            out.setdefault((e["provider"], company_key(e["company"])), []).append(
                f"{e['provider']}:{e['company']}")
    return out


def _board_counts(rec: dict, boards: dict[tuple[str, str], list[str]]) -> int | None:
    """How many postings the record's own board listed this run, or None
    when the board did not answer (a missing posting then means nothing).
    A company no longer in the config is judged by its provider: every
    board of it must have answered."""
    provider = rec.get("source", "")
    labels = boards.get((provider, company_key(rec.get("company", "")))) or [
        k for k in health._current if k.split(":")[0] == provider]
    entries = [health._current.get(label) for label in labels]
    if not entries or not all(e and e["ok"] for e in entries):
        return None
    return sum(e["count"] for e in entries)


def _google_alive(url: str, title: str) -> bool | None:
    """Dead Google postings still return 200 with a generic page; a live one
    embeds the job title in the server-rendered HTML."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        if resp.status_code == 404:
            return False
        if resp.status_code != 200 or len(title) < 8:
            return None
        return title[:25].lower() in resp.text.lower()
    except Exception as e:  # noqa: BLE001
        log.debug("google liveness check failed for %s: %s", url, e)
        return None


def _microsoft_alive(url: str) -> bool | None:
    """True/False when determinable, None on any doubt. A refusal is no
    answer, and after the fetch was refused for good nothing is asked."""
    if hyperscalers.microsoft_refusing:
        return None
    try:
        pid = url.rstrip("/").split("/")[-1]
        resp = requests.get(MS_JOB_API.format(pid=pid),
                            params={"domain": "microsoft.com"},
                            headers=HEADERS, timeout=20)
        if resp.status_code in (403, 429):
            hyperscalers.microsoft_refusing = True
            return None
        job = resp.json()
        display_id = str(job.get("display_job_id") or "")
        if not display_id:
            return None
        time.sleep(0.3)
        found = requests.get(MS_SEARCH_API,
                             params={"domain": "microsoft.com",
                                     "query": display_id, "num": 5},
                             headers=HEADERS, timeout=20)
        if found.status_code != 200:
            hyperscalers.microsoft_refusing = found.status_code in (403, 429)
            return None
        positions = found.json()["data"]["positions"]
        return any(str(p.get("displayJobId")) == display_id for p in positions)
    except Exception as e:  # noqa: BLE001
        log.debug("microsoft liveness check failed for %s: %s", url, e)
        return None


def _workday_alive(url: str) -> bool | None:
    m = WORKDAY_URL.match(url)
    if not m:
        return None
    tenant, wd, site, path = m.groups()
    if workday_cache_loaded():
        # The cache was fetched where Workday answers; this network is
        # refused, so a URL the cache lacks waits for the next fetch.
        return workday_cached_alive(url)
    try:
        resp = workday_request("GET", f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/job/{path}",
                               headers={**HEADERS, "Accept": "application/json"}, timeout=20)
        if resp.status_code == 404:
            return False
        if resp.status_code == 403 and _workday_error(resp) == "S22":
            return _workday_listed(tenant, wd, site, path)
        return True if resp.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        log.debug("workday liveness check failed for %s: %s", url, e)
        return None


def _workday_error(resp) -> str:
    try:
        return str(resp.json().get("errorCode") or "")
    except ValueError:
        return ""


def _workday_listed(tenant: str, wd: str, site: str, path: str) -> bool | None:
    """Whether the site's own search still lists the posting's requisition
    ID. Some tenants answer a removed posting with 403 S22 instead of 404."""
    m = WORKDAY_REQ.search(path)
    if not m:
        return None
    req = m.group(1)
    time.sleep(0.3)
    resp = workday_request("POST", f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
                         headers={**HEADERS, "Accept": "application/json"}, timeout=20,
                         json={"searchText": req, "limit": 20, "offset": 0, "appliedFacets": {}})
    if resp.status_code != 200:
        return None
    body = resp.json()
    postings = body.get("jobPostings") or []
    # The search matches prefixes (WD23229 finds WD232293), so compare IDs.
    if any((hit := WORKDAY_REQ.search(j.get("externalPath") or "")) and hit.group(1) == req
           for j in postings):
        return True
    return False if (body.get("total") or 0) <= len(postings) else None


def _successfactors_alive(url: str, title: str = "") -> bool | None:
    """A removed posting either redirects to /errorpage/ or (PG&E and
    NextEra, seen 2026-10-02) still answers 200 with the site's
    job-details shell: the title tag but no posting on the page. A shell
    alone is not proof (one bad page load would close a live posting for
    good), so it counts as removed only when the site's own search for the
    title no longer lists the posting either. A live page has the title
    field (PG&E) or the posting block (both sites). Anything else is
    unknown."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20, allow_redirects=True)
    except Exception as e:  # noqa: BLE001
        log.debug("successfactors liveness check failed for %s: %s", url, e)
        return None
    if "/errorpage" in resp.url:
        return False
    if resp.status_code != 200:
        return None
    if SF_TITLE_FIELD in resp.text or successfactors.page_description(resp.text):
        return True
    if "/job/" in resp.url and SF_DETAILS_TITLE.search(resp.text):
        listed = _sf_listed(url, title)
        return None if listed is None else listed
    return None


def _sf_listed(url: str, title: str, max_pages: int = 20) -> bool | None:
    """Whether the site's search for `title` lists this posting's
    requisition number, paging through the results. Only job links count:
    the search box echoes the query, and a query with no matches falls back
    to a default list. None when the search can't be read or runs past
    `max_pages` without an answer. A broad title can match a couple of
    hundred postings (NextEra, 2026-10-02: 228, ten pages); a quoted search
    would be narrower, but the site gives no sign when a phrase matches
    nothing, so it could not prove a posting gone."""
    m = SF_REQ_ID.search(urlparse(url).path)
    if not m or not title.strip():
        return None
    search = f"https://{urlparse(url).netloc}/search/"
    seen: set[str] = set()
    start = 0
    for page in range(max_pages):
        try:
            resp = requests.get(search, params={"q": title, "startrow": start},
                                headers=HEADERS, timeout=20)
        except requests.RequestException:
            return None
        if resp.status_code != 200:
            return None
        ids = list(dict.fromkeys(SF_JOB_LINK.findall(resp.text)))
        if not ids:
            return None if page == 0 else False
        if m.group(1) in ids:
            return True
        if set(ids) <= seen:  # past the last page: the search repeats it
            return False
        seen.update(ids)
        start += len(ids)
        time.sleep(0.3)
    return None


def _sf_legacy_alive(url: str) -> bool | None:
    """The older SuccessFactors portal (career4.successfactors.com/career?
    ...career_job_req_id=, which Indeed passes through as NRG's apply link)
    answers 200 for a removed posting with an explicit notice. A closure is
    permanent, so the notice must come back on two separate loads. A page
    that loads without it is a posting; anything else is unknown."""
    for attempt in range(2):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30)
        except Exception as e:  # noqa: BLE001
            log.debug("successfactors portal check failed for %s: %s", url, e)
            return None
        if resp.status_code != 200:
            return None
        if SF_LEGACY_GONE not in resp.text:
            return True
        if attempt == 0:
            time.sleep(2)
    return False


def _workday_job_url(url: str) -> str:
    """A Workday posting link without the query or the apply-flow tail
    (/apply, /apply/applyManually, ...), which the CxS job API would 404."""
    return re.sub(r"/apply(?:/.*)?$", "", url.split("?")[0].split("#")[0]).rstrip("/")


# Indeed keeps showing some postings after the employer removes them
# (NRG, 2026-10-02: Indeed live, NRG's own site and apply link gone). For an
# Indeed copy whose own apply link is an employer page one of PROBES can
# read, that page decides too: (pattern, PROBES source, link normalizer).
# Google is left out: its check matches the title, which Indeed can word
# differently.
APPLY_LINKS = (
    (re.compile(r"\.myworkdayjobs\.com/"), "workday", _workday_job_url),
    (re.compile(r"amazon\.jobs/(?:[a-z-]+/)?jobs/\d+"), "amazon", lambda url: url),
    (re.compile(r"successfactors\.(?:com|eu)/career\?.*career_job_req_id="),
     "successfactors-portal", lambda url: url),
)
# Per employer type, apply-link closes get their own mass-closure guard,
# with a lower floor than SUSPECT_MIN: these groups are small.
APPLY_SUSPECT_MIN = 5


def _apply_target(rec: dict) -> tuple[str, str] | None:
    """(PROBES source, link) for an Indeed record's own employer apply
    link, or None. A link borrowed from a same-titled posting elsewhere
    (state.split_new twins) is never probed: its removal says nothing
    about this one."""
    url = rec.get("apply_url") or ""
    if not url or not rec.get("apply_url_own"):
        return None
    for pattern, source, normalize in APPLY_LINKS:
        if pattern.search(url):
            return source, normalize(url)
    return None


def _status_alive(url: str, headers: dict | None = None) -> bool | None:
    """For sites whose removed postings answer 404 or 410 (amazon.jobs, the
    SmartRecruiters and Eightfold APIs, Paradox and Phenom job pages)."""
    try:
        resp = requests.get(url, headers={**HEADERS, **(headers or {})}, timeout=20)
        if resp.status_code in (404, 410):
            return False
        return True if resp.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        log.debug("liveness check failed for %s: %s", url, e)
        return None


_GONE_NOTICE = re.compile(
    r"no longer (available|accepting|open|active|posted)|(position|job|requisition|opening) "
    r"(has been |is )?(filled|closed|expired|removed)|job (you are looking for|you requested) "
    r"(is|was|could not|cannot|can't)|this (job|posting) (has )?(expired|closed)", re.I)


def _page_alive(url: str, posting_id: str) -> bool | None:
    """For iCIMS and Avature job pages, which answer a removed posting with
    a 404, a redirect to the search page, or a 200 page with a notice."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
    except Exception as e:  # noqa: BLE001
        log.debug("liveness check failed for %s: %s", url, e)
        return None
    if resp.status_code in (404, 410):
        return False
    if resp.status_code != 200:
        return None
    if posting_id and posting_id not in (resp.url or url):
        return False          # sent on to the search page
    return not _GONE_NOTICE.search(resp.text)


def _icims_alive(url: str) -> bool | None:
    m = re.search(r"/jobs/(\d+)/", url)
    return _page_alive(url, m.group(1)) if m else None


def _avature_alive(url: str) -> bool | None:
    m = re.search(r"/FolderDetail/[^/]+/(\d+)", url)
    return _page_alive(url, m.group(1)) if m else None


class Throttled(Exception):
    """A site refused the probe for its rate (429): no answer, and no more asking this run."""


LINKEDIN_PROBES_PER_RUN = 8
LINKEDIN_PROBE_PAUSE = 3


def _linkedin_alive(url: str) -> bool | None:
    """LinkedIn's signed-out posting view answers 404 for a posting it no
    longer has, and shows "No longer accepting applications" for a closed
    one. A throttled answer (429) is no answer."""
    m = re.search(r"linkedin\.com/jobs/view/(?:[^/?]*-)?(\d+)", url)
    if not m:
        return None
    try:
        resp = requests.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}",
                            headers=HEADERS, timeout=20)
    except Exception as e:  # noqa: BLE001
        log.debug("liveness check failed for %s: %s", url, e)
        return None
    if resp.status_code in (429, 999):
        raise Throttled(f"HTTP {resp.status_code}")
    if resp.status_code in (404, 410):
        return False
    if resp.status_code != 200:
        return None
    return "no longer accepting applications" not in resp.text.casefold()


def _eightfold_alive(url: str) -> bool | None:
    """Eightfold's position API answers 404 for a posting it no longer has."""
    m = re.match(r"(https://[^/]+)/careers/job/(\d+)\?domain=([\w.-]+)", url)
    if not m:
        return None
    base, pid, domain = m.groups()
    return _status_alive(f"{base}/api/pcsx/position_details?position_id={pid}&domain={domain}")


def _oracle_alive(url: str) -> bool | None:
    """Oracle Recruiting's details API answers 200 with no items for a
    requisition the site no longer lists."""
    m = re.match(r"(https://[^/]+)/hcmUI/CandidateExperience/en/sites/([^/]+)/job/(\d+)", url)
    if not m:
        return None
    host, site, rid = m.groups()
    try:
        resp = requests.get(f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                            f"?onlyData=true&finder=ById;Id=%22{rid}%22,siteNumber={site}",
                            headers={**HEADERS, "Accept": "application/json"}, timeout=20)
        if resp.status_code != 200:
            return None
        items = resp.json().get("items")
        if not isinstance(items, list):
            return None   # not the answer this API gives: unknown, not gone
        return bool(items)
    except Exception as e:  # noqa: BLE001
        log.debug("oracle liveness check failed for %s: %s", url, e)
        return None


def _smartrecruiters_alive(url: str) -> bool | None:
    m = re.match(r"https://jobs\.smartrecruiters\.com/([^/]+)/(\d+)", url)
    if not m:
        return None
    return _status_alive(f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}")


def _jibe_alive(url: str) -> bool | None:
    """Jibe's search is fuzzy, so a hit counts only when its req_id matches."""
    m = re.match(r"(https://[^/]+)(?:/careers-home)?/jobs/([^/?]+)", url)
    if not m:
        return None
    base, req_id = m.groups()
    try:
        resp = requests.get(f"{base}/api/jobs", headers={**HEADERS, "Accept": "application/json"},
                            params={"keywords": req_id, "page": 1, "limit": 10, "internal": "false"},
                            timeout=20)
        if resp.status_code != 200:
            return None
        jobs = resp.json().get("jobs") or []
        return any(str((j.get("data") or {}).get("req_id")) == req_id for j in jobs)
    except Exception as e:  # noqa: BLE001
        log.debug("jibe liveness check failed for %s: %s", url, e)
        return None


def indeed_headers() -> dict | None:
    """Request headers for Indeed's mobile GraphQL API, built on the app
    headers jobspy ships (jobspy 1.4 renamed api_headers to headers). None
    when jobspy is missing or neither constant carries the API key."""
    try:
        from jobspy.indeed import constant  # noqa: PLC0415 - optional dep
    except ImportError:
        return None
    for name in ("api_headers", "headers"):
        found = getattr(constant, name, None)
        if isinstance(found, dict) and "indeed-api-key" in found:
            return {**found, "indeed-co": "US", "indeed-locale": "en-US"}
    return None


def _indeed_expired(keys: list[str]) -> dict[str, bool] | None:
    """{key: expired} for every key the API still knows. None when the API
    is unavailable (jobspy not installed, HTTP error, GraphQL error) so the
    caller leaves everything open."""
    headers = indeed_headers()
    if headers is None:
        log.warning("jobspy's Indeed app headers not found; Indeed liveness probe skipped")
        return None
    out: dict[str, bool] = {}
    for i in range(0, len(keys), INDEED_BATCH):
        batch = keys[i:i + INDEED_BATCH]
        try:
            resp = requests.post(INDEED_API, headers=headers, timeout=60,
                                 json={"query": INDEED_QUERY, "variables": {"keys": batch}})
            payload = resp.json()
            if resp.status_code != 200 or payload.get("errors"):
                log.warning("Indeed liveness probe failed: %s %s", resp.status_code,
                            str(payload.get("errors", ""))[:200])
                return None
            for item in payload["data"]["jobData"]["results"]:
                job = item.get("job") or {}
                if job.get("key"):
                    out[job["key"]] = bool(job.get("expired"))
        except Exception as e:  # noqa: BLE001
            log.warning("Indeed liveness probe failed: %s", e)
            return None
        time.sleep(0.5)
    return out


# Per-posting probes: True alive, False definitively gone, None unknown.
PROBES = {
    "microsoft": lambda rec: _microsoft_alive(rec.get("url", "")),
    "google-careers": lambda rec: _google_alive(rec.get("url", ""), rec.get("title", "")),
    "workday": lambda rec: _workday_alive(rec.get("url", "")),
    "successfactors": lambda rec: _successfactors_alive(rec.get("url", ""), rec.get("title", "")),
    "amazon": lambda rec: _status_alive(rec.get("url", "")),
    "smartrecruiters": lambda rec: _smartrecruiters_alive(rec.get("url", "")),
    "jibe": lambda rec: _jibe_alive(rec.get("url", "")),
    "eightfold": lambda rec: _eightfold_alive(rec.get("url", "")),
    "paradox": lambda rec: _status_alive(rec.get("url", "")),
    "phenom": lambda rec: _status_alive(rec.get("url", "")),
    "oracle": lambda rec: _oracle_alive(rec.get("url", "")),
    # Not yet seen what a removed posting answers: only a 404 or 410 closes.
    "linkedin": lambda rec: _linkedin_alive(rec.get("url", "")),
    "icims": lambda rec: _icims_alive(rec.get("url", "")),
    "avature": lambda rec: _avature_alive(rec.get("url", "")),
    # No source of this name: it reads Indeed copies' NRG-style apply links.
    "successfactors-portal": lambda rec: _sf_legacy_alive(rec.get("url", "")),
}


def probe_dead(records: dict[str, dict],
               alive: set[tuple[str, str]] | None = None) -> dict[str, set[str]]:
    """{source: job_ids found dead} for the given active records, using the
    Indeed batch API and the per-posting probes. Each (key, job_id) found
    alive is added to `alive`; the rest got no clear answer. Records from sources with
    no probe are left alone and named in the log."""
    by_source: dict[str, dict[str, dict]] = {}
    for job_id, rec in records.items():
        by_source.setdefault(rec.get("source", ""), {})[job_id] = rec

    alive = set() if alive is None else alive
    dead: dict[str, set[str]] = {}
    probed_counts: dict[str, int] = {}
    if "indeed" in by_source:
        keyed = {jid: INDEED_KEY.search(rec.get("url", "")) for jid, rec in by_source["indeed"].items()}
        keyed = {jid: m.group(1) for jid, m in keyed.items() if m}
        verdict = _indeed_expired(sorted(set(keyed.values()))) if keyed else {}
        if verdict is not None:
            dead["indeed"] = {jid for jid, key in keyed.items()
                              if key not in verdict or verdict[key]}
            alive |= {("indeed", jid) for jid in keyed.keys() - dead["indeed"]}
    for source, recs in by_source.items():
        probe = PROBES.get(source)
        if source == "indeed" or source in ATS_PROVIDERS:
            continue
        if probe is None:
            log.info("No liveness probe for source %r: %d posting(s) stay open",
                     source, len(recs))
            continue
        found = set()
        items = list(recs.items())
        if source == "linkedin":
            # LinkedIn refuses a burst (429): a few a run, those waiting for
            # a second look first, then the longest unchecked, and none
            # after a refusal, so every record is reached in turn.
            items.sort(key=lambda kv: (not kv[1].get("missing_since"),
                                       kv[1].get("probed_at") or kv[1].get("first_seen", "")))
            items = items[:LINKEDIN_PROBES_PER_RUN]
        probed = 0
        for jid, rec in items:
            time.sleep(LINKEDIN_PROBE_PAUSE if source == "linkedin" else 0.3)
            try:
                verdict = probe(rec)
            except Throttled as e:
                log.warning("%s probes refused (%s): the rest wait for the next run", source, e)
                break
            probed += 1
            if source == "linkedin":
                rec["probed_at"] = _today()
            if verdict is False:
                found.add(jid)
            elif verdict:
                alive.add((source, jid))
        dead[source] = found
        probed_counts[source] = probed

    # Indeed copies whose employer page is gone (see APPLY_LINKS), grouped
    # by employer type so each group has its own guard below.
    totals = {source: (len(recs), SUSPECT_MIN) for source, recs in by_source.items()}
    # LinkedIn is probed a few a run, oldest checked first, so many dead is
    # normal there; only every one of at least BOARD_SUSPECT_MIN answers
    # "gone" looks like a broken probe.
    n = probed_counts.get("linkedin", 0)
    if n >= BOARD_SUSPECT_MIN and len(dead.get("linkedin", ())) == n:
        log.warning("PROBE SUSPECT linkedin: all %d probed reported dead; closing none this run", n)
        dead["linkedin"] = set()
    already = dead.get("indeed", set())
    groups: dict[str, dict[str, str]] = {}
    for jid, rec in by_source.get("indeed", {}).items():
        target = _apply_target(rec) if jid not in already else None
        if target:
            groups.setdefault(target[0], {})[jid] = target[1]
    for source, links in groups.items():
        verdicts: dict[str, bool | None] = {}
        for url in dict.fromkeys(links.values()):   # one probe per link
            time.sleep(0.3)
            verdicts[url] = PROBES[source]({"url": url})
        key = f"indeed via {source}"
        dead[key] = {jid for jid, url in links.items() if verdicts[url] is False}
        alive |= {(key, jid) for jid, url in links.items() if verdicts[url]}
        totals[key] = (len(links), APPLY_SUSPECT_MIN)

    for source, found in list(dead.items()):
        total, floor = totals[source]
        pending = sum(1 for jid in found if records[jid].get("missing_since"))
        if _mostly_gone(len(found) - pending, pending, total, floor):
            log.warning("PROBE SUSPECT %s: %d of %d reported dead; closing none this run",
                        source, len(found), total)
            dead[source] = set()
    return dead


def _missing_from_boards(seen: dict, raw_jobs: list[Job], config: dict) -> dict[str, int]:
    """{job_id: hours the absence must last} for the open full-list records
    their board no longer lists. Records it lists again are cleared."""
    # Any board of the employer's counts (it may have moved to another
    # provider), but not an aggregator: Indeed keeps listing postings the
    # employer removed.
    listed = [j for j in raw_jobs if j.source not in AGGREGATOR_SOURCES]
    present = {j.job_id for j in listed}
    # The same title counts unless the employer's ids say it is another
    # opening, which would keep a filled one on the board.
    present_groups: dict[tuple, list[Opening]] = {}
    # By the board's own posting id too: an employer renames a role ("Head
    # of PMO" became "VP of Programs") and state.split_new records the new
    # title only after this sweep. 25 of 36 roles that closed and came back
    # in the first half of 2026-12 were renamed.
    present_ids = set()
    for j in listed:
        opening = Opening.of(j)
        present_groups.setdefault(group_key(j.company, j.title), []).append(opening)
        present_ids.update(opening.keys)
    boards = _ats_boards(config)
    tracked: dict[tuple[str, str], int] = {}
    missing: dict[tuple[str, str], list[str]] = {}
    counts: dict[tuple[str, str], int] = {}
    for job_id, rec in seen.items():
        if not rec.get("active", True) or rec.get("source") not in ATS_PROVIDERS:
            continue
        count = _board_counts(rec, boards)
        if count is None:
            continue
        ck = company_key(rec.get("company", ""))
        board = (rec["source"], ck)
        counts[board] = count
        tracked[board] = tracked.get(board, 0) + 1
        opening = Opening.of(rec)
        if (job_id in present or not present_ids.isdisjoint(opening.keys)
                or any(not opening.differs(o) for o in present_groups.get(
                    group_key(rec.get("company", ""), rec.get("title", "")), ()))):
            _seen_again(rec)
        else:
            missing.setdefault(board, []).append(job_id)
    out: dict[str, int] = {}
    for board, ids in missing.items():
        # An empty board, or one that lost most of what it listed, may be a
        # fault on the employer's side that still answers 200.
        pending = sum(1 for i in ids if seen[i].get("missing_since"))
        doubtful = counts[board] == 0 or _mostly_gone(
            len(ids) - pending, pending, tracked[board], BOARD_SUSPECT_MIN)
        if doubtful:
            log.warning("EXPIRY SUSPECT %s %s: %d of %d tracked postings missing, %d listed; "
                        "closing only after %d days", *board, len(ids), tracked[board],
                        counts[board], DOUBTFUL_HOURS // 24)
        out.update(dict.fromkeys(ids, DOUBTFUL_HOURS if doubtful else CONFIRM_HOURS))
    return out


def _employer_listed(raw_jobs: list[Job]) -> set[tuple]:
    """Opening keys of this run's postings on employers' own sites, less
    those the Workday cache found gone: a Workday search can still list one."""
    keys: set[tuple] = set()
    for j in raw_jobs:
        if j.source in AGGREGATOR_SOURCES:
            continue
        if j.source == "workday" and workday_cached_alive(j.url) is False:
            continue
        keys.update(Opening.of(j).keys)
    return keys


def sweep(seen: dict, raw_jobs: list[Job], config: dict) -> list[dict]:
    """Mark closed postings inactive in-place. Returns the records closed."""
    closed: list[dict] = []
    now = datetime.now(timezone.utc)
    for rec in seen.values():   # archived while waiting: a restored record starts over
        if not rec.get("active", True):
            _seen_again(rec)
    for job_id, hours in _missing_from_boards(seen, raw_jobs, config).items():
        if _confirmed(seen[job_id], seen[job_id]["source"], now, hours):
            _close(seen[job_id])
            closed.append(seen[job_id])

    alive: set[tuple[str, str]] = set()
    dead = probe_dead({job_id: rec for job_id, rec in seen.items()
                       if rec.get("active", True) and rec.get("source") not in ATS_PROVIDERS}, alive)
    # An expired Indeed copy says nothing about the employer's own posting
    # (Flex's Axiom roles, 2026-12-17: Indeed dropped them while their
    # Workday postings stayed up, and the closed records could not reopen).
    # The record stays open while the employer lists the opening this run
    # (split_new then gives it the employer's link), or while its own
    # employer apply page is up (Xcel, 2026-12-17: the Workday search did
    # not list it, the page itself was live). Not when another open record
    # holds that opening (split_new gives the listing to that one, so this
    # copy would never be relinked), nor when the cache found the record's
    # own Workday page gone.
    employer = _employer_listed(raw_jobs)
    holders = Counter(k for rec in seen.values() if rec.get("active", True)
                      for k in set(Opening.of(rec).keys))
    for source, job_id in [(s, j) for s in dead if s in AGGREGATOR_SOURCES for j in list(dead[s])]:
        rec = seen[job_id]
        keys = set(Opening.of(rec).keys)
        if not all(holders[k] == 1 for k in keys):
            continue
        # Only Workday's page answer is trusted to hold one open: Amazon
        # and SuccessFactors can answer a removed posting with a 200 page.
        target = _apply_target(rec)
        page = PROBES[target[0]]({"url": target[1]}) if target else None
        if (page is True and target[0] == "workday") or (keys & employer and page is not False):
            dead[source].discard(job_id)
            alive.add((source, job_id))
            if page is True and source == "indeed":
                alive.add((f"indeed via {target[0]}", job_id))
    for source, ids in dead.items():
        # The laptop's cache answers for Workday, and two runs can read the
        # same one: its answer is as old as the fetch, not the run.
        observed = (workday_cache_time() or now) if source.endswith("workday") else now
        for job_id in ids:
            if _confirmed(seen[job_id], source, observed, CONFIRM_HOURS):
                _close(seen[job_id])
                closed.append(seen[job_id])
    # Only the check that found a posting gone can clear it: Indeed often
    # still lists one whose employer page is gone. No answer clears nothing.
    for check, job_id in alive:
        if seen[job_id].get("missing_source") == check:
            _seen_again(seen[job_id])

    waiting = [r for r in seen.values() if r.get("active", True) and r.get("missing_since")]
    if closed or waiting:
        by_source = lambda recs: ", ".join(  # noqa: E731
            f"{s} {n}" for s, n in sorted(Counter(r.get("source", "") for r in recs).items())) or "none"
        log.info("Expiry sweep: closed %d postings (%s); %d waiting for a second look (%s)",
                 len(closed), by_source(closed), len(waiting), by_source(waiting))
    return closed
