"""Mark tracked postings as closed so the dashboard doesn't link to dead jobs.

A posting closes only when its source says it is gone. Never on a timer: the
30-day age-out this replaced had closed 472 Indeed postings of which two
thirds were still open, while a fifth of the "active" ones had expired.

Two tiers, by how each source can be checked:

1. Full-list sources (greenhouse/lever/ashby/rippling boards; radancy/hibob/adp/
   breezy careers sites; the Edged feed): every run fetches the employer's
   FULL posting list, so a tracked posting missing from today's snapshot is
   closed. Exact and free. Skipped for a provider if any of its boards
   failed to fetch this run (otherwise an outage would mass-expire jobs).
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
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

from . import health
from .models import Job
from .sources import successfactors
from .sources.workday import cache_loaded as workday_cache_loaded
from .sources.workday import cached_alive as workday_cached_alive
from .sources.workday import request as workday_request
from .util import HEADERS, group_key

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


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _close(rec: dict) -> None:
    rec["active"] = False
    rec["closed"] = _today()


def _healthy_ats_providers() -> set[str]:
    """Providers whose boards ALL fetched cleanly this run."""
    by_provider: dict[str, list[bool]] = {}
    for source, entry in health._current.items():
        provider = source.split(":")[0]
        if provider in ATS_PROVIDERS:
            by_provider.setdefault(provider, []).append(entry["ok"])
    return {p for p, oks in by_provider.items() if oks and all(oks)}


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
    """True/False when determinable, None on any doubt."""
    try:
        pid = url.rstrip("/").split("/")[-1]
        job = requests.get(MS_JOB_API.format(pid=pid),
                           params={"domain": "microsoft.com"},
                           headers=HEADERS, timeout=20).json()
        display_id = str(job.get("display_job_id") or "")
        if not display_id:
            return None
        time.sleep(0.3)
        found = requests.get(MS_SEARCH_API,
                             params={"domain": "microsoft.com",
                                     "query": display_id, "num": 5},
                             headers=HEADERS, timeout=20).json()
        positions = found.get("data", {}).get("positions", [])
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
    permanent, so the notice must come back on two separate loads; any
    other page is unknown."""
    for attempt in range(2):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30)
        except Exception as e:  # noqa: BLE001
            log.debug("successfactors portal check failed for %s: %s", url, e)
            return None
        if resp.status_code != 200 or SF_LEGACY_GONE not in resp.text:
            return None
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


def _eightfold_alive(url: str) -> bool | None:
    """Eightfold's position API answers 404 for a posting it no longer has."""
    m = re.match(r"(https://[^/]+)/careers/job/(\d+)\?domain=([\w.-]+)", url)
    if not m:
        return None
    base, pid, domain = m.groups()
    return _status_alive(f"{base}/api/pcsx/position_details?position_id={pid}&domain={domain}")


def _smartrecruiters_alive(url: str) -> bool | None:
    m = re.match(r"https://jobs\.smartrecruiters\.com/([^/]+)/(\d+)", url)
    if not m:
        return None
    return _status_alive(f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}")


def _jibe_alive(url: str) -> bool | None:
    """Jibe's search is fuzzy, so a hit counts only when its req_id matches."""
    m = re.match(r"(https://[^/]+)/careers-home/jobs/([^/?]+)", url)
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
    # No source of this name: it reads Indeed copies' NRG-style apply links.
    "successfactors-portal": lambda rec: _sf_legacy_alive(rec.get("url", "")),
}


def probe_dead(records: dict[str, dict]) -> dict[str, set[str]]:
    """{source: job_ids found dead} for the given active records, using the
    Indeed batch API and the per-posting probes. Records from sources with
    no probe are left alone and named in the log."""
    by_source: dict[str, dict[str, dict]] = {}
    for job_id, rec in records.items():
        by_source.setdefault(rec.get("source", ""), {})[job_id] = rec

    dead: dict[str, set[str]] = {}
    if "indeed" in by_source:
        keyed = {jid: INDEED_KEY.search(rec.get("url", "")) for jid, rec in by_source["indeed"].items()}
        keyed = {jid: m.group(1) for jid, m in keyed.items() if m}
        verdict = _indeed_expired(sorted(set(keyed.values()))) if keyed else {}
        if verdict is not None:
            dead["indeed"] = {jid for jid, key in keyed.items()
                              if key not in verdict or verdict[key]}
    for source, recs in by_source.items():
        probe = PROBES.get(source)
        if source == "indeed" or source in ATS_PROVIDERS:
            continue
        if probe is None:
            log.info("No liveness probe for source %r: %d posting(s) stay open",
                     source, len(recs))
            continue
        found = set()
        for jid, rec in recs.items():
            time.sleep(0.3)
            if probe(rec) is False:
                found.add(jid)
        dead[source] = found

    # Indeed copies whose employer page is gone (see APPLY_LINKS), grouped
    # by employer type so each group has its own guard below.
    totals = {source: (len(recs), SUSPECT_MIN) for source, recs in by_source.items()}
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
        totals[key] = (len(links), APPLY_SUSPECT_MIN)

    for source, found in list(dead.items()):
        total, floor = totals[source]
        if len(found) >= floor and len(found) / total > SUSPECT_DEAD_SHARE:
            log.warning("PROBE SUSPECT %s: %d of %d reported dead; closing none this run",
                        source, len(found), total)
            dead[source] = set()
    return dead


def sweep(seen: dict, raw_jobs: list[Job], config: dict) -> list[dict]:
    """Mark closed postings inactive in-place. Returns the records closed."""
    closed: list[dict] = []
    present = {j.job_id for j in raw_jobs}
    present_groups = {group_key(j.company, j.title) for j in raw_jobs}
    healthy = _healthy_ats_providers()

    to_probe: dict[str, dict] = {}
    for job_id, rec in seen.items():
        if not rec.get("active", True):
            continue
        source = rec.get("source", "")
        if source in ATS_PROVIDERS:
            if (source in healthy and job_id not in present
                    and group_key(rec.get("company", ""),
                                  rec.get("title", "")) not in present_groups):
                _close(rec)
                closed.append(rec)
        else:
            to_probe[job_id] = rec

    dead = probe_dead(to_probe)
    for source, ids in dead.items():
        for job_id in ids:
            _close(seen[job_id])
            closed.append(seen[job_id])

    if closed:
        log.info("Expiry sweep: closed %d postings (%s)", len(closed),
                 ", ".join(f"{s} {len(ids)}" for s, ids in sorted(dead.items()) if ids) or "snapshot diff")
    return closed
