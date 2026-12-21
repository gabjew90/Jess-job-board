"""Employer careers sites that render in JavaScript but are fed by public
JSON endpoints — the vendor platforms behind them:

- radancy  (jobsapi-google.m-cloud.io; Southern California Edison and many
           large employers on Radancy/"CWS" WordPress career sites)
- hibob    ({slug}.careers.hibob.com; IREN)
- adp      (ADP WorkforceNow recruitment; Applied Digital)
- jibe     (Jibe/iCIMS careers sites; AMD)
- oracle    (Oracle Recruiting Cloud "CandidateExperience" sites; Vertiv,
           Oracle). Public REST search, one page of 25 per term, with a
           detail call per kept posting for its description.
- eightfold, paradox, phenom (the employer's own job search in front of
           Workday, which refuses automated requests: NVIDIA, Micron, HP;
           GE Vernova, Hitachi, Xcel Energy; ABB, QTS). Keyword searches
           like jibe, two pages of ten per term, each with a liveness probe
           in expiry.PROBES.

None of these pages carry postings in their HTML, so `requests` against the
page sees nothing and Indeed was the only path to them. Each endpoint here
was found by loading the careers page in headless Chromium and capturing
the JSON calls it makes (scripts/probe_careers_site.js). The pipeline itself
needs no browser: once the endpoint is known, plain HTTP fetches it.

radancy, hibob and adp return the employer's FULL posting list, so the
expiry sweep snapshot-diffs them exactly (see expiry.ATS_PROVIDERS). jibe is
a keyword search (thousands of postings per employer), so it runs per search
term like Workday and expires by age.

Config "career_sites": one entry per employer —
  {"provider": "radancy", "company": ..., "tenant": <companyName uuid>}
  {"provider": "hibob",   "company": ..., "slug": <subdomain>}
  {"provider": "adp",     "company": ..., "cid": ..., "ccId": ...}
  {"provider": "jibe",    "company": ..., "base": "https://careers.x.com"}
  {"provider": "eightfold", "company": ..., "base": ..., "domain": "x.com"}
  {"provider": "paradox", "company": ..., "base": ..., "country": "US"}
  {"provider": "phenom",  "company": ..., "base": "https://careers.x.com/us/en",
   "country": "United States of America"}
  {"provider": "oracle",  "company": ..., "host": "https://x.fa.us2.oraclecloud.com",
   "site": "CX_1", "country": "US"}
Optional "keep_all": true bypasses the keyword filter (mission-pure employers).
"""
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote, unquote

import requests

from .. import health
from ..models import Job
from ..util import HEADERS, extract_pay, infer_work_mode, listing_key, strip_html
from .searches import each_term

log = logging.getLogger(__name__)

PAGE = 100
RADANCY_URL = "https://jobsapi-google.m-cloud.io/api/job/search"
ADP_API = ("https://workforcenow.adp.com/mascsr/default/careercenter/public/"
           "events/staffing/v1/job-requisitions")
ADP_PAGE = ("https://workforcenow.adp.com/mascsr/default/mdf/recruitment/"
            "recruitment.html")

_MODE = {"hybrid": "hybrid", "remote": "remote", "onsite": "onsite",
         "on site": "onsite", "on-site": "onsite"}


def _mode(value: str, title: str, location: str, desc: str) -> str:
    """Structured work-mode field when present, else text inference."""
    return _MODE.get((value or "").strip().lower()) or infer_work_mode(title, location, desc)


def _range(lo, hi, unit: str, currency: str = "") -> str:
    try:
        cur = "" if currency in ("", "USD") else f" {currency}"
        return f"${float(lo):,.0f}–${float(hi):,.0f}/{unit}{cur}"
    except (TypeError, ValueError):
        return ""


def _range_from_text(text: str) -> str:
    """'$161,700 - $242,600' / '$22.50 - $30.00' → project range format,
    unit by magnitude (hourly figures are always well under 2,000)."""
    nums = re.findall(r"\$\s?([\d,]+(?:\.\d+)?)", text or "")
    if len(nums) != 2:
        return ""
    lo, hi = (float(n.replace(",", "")) for n in nums)
    return _range(lo, hi, "hr" if hi < 2000 else "yr")


def label(entry: dict) -> str:
    return f"{entry.get('provider')}:{entry.get('company')}"


def fetch_radancy(entry: dict, terms: list[str]) -> list[Job]:
    """Full list. `tenant` is the uuid in the site's companyName parameter
    (`companies/<uuid>`), visible in the search page's API calls.
    Sorted by publish time so offset paging is stable; an incomplete
    snapshot raises so the expiry sweep will not treat missing jobs as closed.
    """
    company_name = f"companies/{entry['tenant']}"
    jobs: dict[tuple, Job] = {}
    seen_ids: set = set()
    offset, total = 0, None
    while True:
        resp = requests.get(RADANCY_URL, headers=HEADERS, timeout=30, params={
            "pageSize": PAGE, "offset": offset, "companyName": company_name,
            "query": "", "orderBy": "posting_publish_time desc",
        })
        resp.raise_for_status()
        payload = resp.json()
        # Judge completeness against the FIRST page's total: a posting
        # published mid-crawl shifts later pages by one row (a duplicate,
        # harmless) and bumps the reported total, which must not read as a
        # failed snapshot. A posting removed mid-crawl still trips the check.
        if total is None:
            total = payload.get("totalHits", 0)
        results = payload.get("searchResults") or []
        for r in results:
            j = r.get("job") or {}
            seen_ids.add(j.get("id"))
            desc = strip_html(j.get("description", ""))
            title = j.get("title", "")
            location = ", ".join(x for x in (j.get("primary_city"), j.get("primary_state")) if x)
            job = Job(
                title=title,
                # `brand` is the hiring entity on multi-brand sites (Southern
                # California Edison vs Edison International).
                company=j.get("brand") or entry["company"],
                location=location,
                url=j.get("url") or entry.get("site", ""),
                source="radancy",
                description=desc,
                date_posted=(j.get("open_date") or "")[:10],
                pay=_range_from_text(j.get("salary") or "") or extract_pay(desc),
                work_mode=_mode(j.get("location_type"), title, location, desc),
            )
            jobs[listing_key(job)] = job
        offset += len(results)
        if not results or offset >= total:
            break
        time.sleep(0.5)
    if len(seen_ids) < total:
        raise RuntimeError(f"incomplete snapshot: {len(seen_ids)} of {total} postings")
    return list(jobs.values())


def fetch_hibob(entry: dict, terms: list[str]) -> list[Job]:
    """Full list. The feed answers 401 without the career site as Referer."""
    base = f"https://{entry['slug']}.careers.hibob.com"
    resp = requests.get(f"{base}/api/job-ad", timeout=30,
                        headers={**HEADERS, "Accept": "application/json",
                                 "Referer": f"{base}/jobs"})
    resp.raise_for_status()
    jobs = []
    for j in resp.json().get("jobAdDetails") or []:
        # `benefits` is company-wide boilerplate; the other three sections
        # describe the role.
        desc = strip_html(" ".join(j.get(k) or "" for k in
                                   ("description", "responsibilities", "requirements")))
        title = j.get("title", "")
        location = j.get("site", "")
        lo, hi = j.get("payTransparencyMinSalary"), j.get("payTransparencyMaxSalary")
        period = (j.get("payTransparencySalaryPayPeriod") or "").lower()
        pay = (_range(lo, hi, "hr" if "hour" in period else "yr",
                      j.get("payTransparencySalaryCurrency") or "")
               if lo and hi else extract_pay(desc))
        jobs.append(Job(
            title=title,
            company=entry["company"],
            location=location,
            url=f"{base}/jobs/{j.get('id')}",
            source="hibob",
            description=desc,
            date_posted=(j.get("publishedAt") or "")[:10],
            pay=pay,
            work_mode=_mode(j.get("workspaceType"), title, location, desc),
        ))
    return jobs


def fetch_adp(entry: dict, terms: list[str]) -> list[Job]:
    """Full list; descriptions come from a per-requisition call. `cid` and
    `ccId` are the parameters of the employer's recruitment.html URL."""
    common = {"cid": entry["cid"], "ccId": entry["ccId"], "lang": "en_US"}
    reqs = []
    skip = 0
    while True:
        resp = requests.get(ADP_API, headers={**HEADERS, "Accept": "application/json"},
                            params={**common, "$top": PAGE, "$skip": skip}, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
        page = payload.get("jobRequisitions") or []
        reqs.extend(page)
        total = (payload.get("meta") or {}).get("totalNumber", len(reqs))
        skip += len(page)
        if not page or skip >= total:
            break
    jobs = []
    for r in reqs:
        item = r.get("itemID", "")
        desc = ""
        try:
            time.sleep(0.3)
            detail = requests.get(f"{ADP_API}/{item}", params=common, timeout=25,
                                  headers={**HEADERS, "Accept": "application/json"}).json()
            desc = strip_html((detail or {}).get("requisitionDescription", ""))
        except Exception as e:  # noqa: BLE001 - a missing description is not fatal
            log.debug("adp detail fetch failed for %s: %s", item, e)
        title = r.get("requisitionTitle", "")
        locs = r.get("requisitionLocations") or [{}]
        location = ((locs[0].get("nameCode") or {}).get("shortName") or "").strip()
        jobs.append(Job(
            title=title,
            company=entry["company"],
            location=location,
            url=f"{ADP_PAGE}?cid={entry['cid']}&ccId={entry['ccId']}&lang=en_US&jobId={item}",
            source="adp",
            description=desc,
            date_posted=(r.get("postDate") or "")[:10],
            pay=extract_pay(desc),
            work_mode=infer_work_mode(title, location, desc),
        ))
    return jobs


def _jibe_pay(data: dict) -> str:
    """AMD publishes the range as two tag fields ("USD $161,210.00/Yr.");
    generic enough to try, extract_pay on the text is the fallback."""
    amounts, currency = [], ""
    for key in ("tags2", "tags3"):
        for tag in data.get(key) or []:
            m = re.search(r"\$\s?([\d,]+)", str(tag))
            if m:
                amounts.append(m.group(1).replace(",", ""))
                # Non-US postings quote local currency with a "$" sign
                # ("TWD NT$2,433,060.00/Yr."): keep the code visible.
                code = re.match(r"\s*([A-Z]{3})\b", str(tag))
                currency = currency or (code.group(1) if code else "")
    if len(amounts) == 2 and amounts[0] != amounts[1]:
        unit = "hr" if "hr" in str(data.get("tags2")).lower() else "yr"
        return _range(amounts[0], amounts[1], unit, currency)
    return ""


JIBE_COUNTRY_PAGES = 5   # pages of 100 read per term when a country filter applies


def _jibe_us(d: dict, location: str) -> bool:
    code = d.get("country_code") or d.get("country")
    if isinstance(code, str) and code.strip():
        return code.strip().upper() in _US_COUNTRY
    return bool(_US_PLACE.search(location))


def fetch_jibe(entry: dict, terms: list[str]) -> list[Job]:
    """Keyword search per term (full-text over descriptions). `base` is the
    careers host; postings deep-link to /careers-home/jobs/<req_id>."""
    base = entry["base"].rstrip("/")
    jobs: dict[tuple, Job] = {}

    def search(term: str) -> None:
        # A country-filtered global site (Schneider Electric) pages on: its
        # first 100 results for "power" are mostly outside the US.
        pages = JIBE_COUNTRY_PAGES if entry.get("country") else 1
        results, total = [], None
        for page in range(1, pages + 1):
            resp = requests.get(f"{base}/api/jobs", headers={**HEADERS, "Accept": "application/json"},
                                params={"keywords": term, "page": page, "limit": PAGE,
                                        "sortBy": "relevance", "descending": "false",
                                        "internal": "false"}, timeout=30)
            resp.raise_for_status()
            payload = resp.json()
            got = payload.get("jobs") or []
            results += got
            total = payload.get("totalCount")
            if len(got) < PAGE or (total is not None and len(results) >= total):
                break
            time.sleep(1)
        for j in results:
            d = j.get("data") or {}
            desc = strip_html(d.get("description", ""))
            for extra in ("responsibilities", "qualifications"):
                text = strip_html(d.get(extra) or "")
                if text and text[:80] not in desc:
                    desc += " " + text
            title = d.get("title", "")
            location = d.get("full_location") or d.get("location_name", "")
            job = Job(
                title=title,
                company=entry["company"],
                location=location,
                url=f"{base}{entry.get('job_path', '/careers-home/jobs')}/"
                    f"{d.get('req_id') or d.get('slug')}?lang=en-us",
                source="jibe",
                description=desc,
                date_posted=(d.get("posted_date") or "")[:10],
                pay=_jibe_pay(d) or extract_pay(desc),
                work_mode=infer_work_mode(title, location, desc),
            )
            if entry.get("country") == "US" and not _jibe_us(d, location):
                continue   # a global site: only US places (Schneider Electric)
            jobs[listing_key(job)] = job
        health.searched(label(entry), term, len(results), total, limit=PAGE * pages)
        time.sleep(1)

    each_term(label(entry), terms, search, jobs)
    return list(jobs.values())


def fetch_page(entry: dict, terms: list[str]) -> list[Job]:
    """A careers page that lists its openings as plain HTML with no ATS
    behind it (Flux Power's HubSpot page: an <h4> title, a <p> with type
    and location, and a link to a PDF job description). Config:

      {"provider": "page", "company": "Flux Power",
       "url": "https://www.fluxpower.com/careers",
       "title_pattern": "<h4[^>]*>(.*?)</h4>",          # group 1 = title
       "location_pattern": "^\\s*<p>(.*?)</p>",           # optional, group 1
       "link_pattern": "href=\"([^\"]+\\.pdf)\""}       # optional, group 1

    Every match of title_pattern is a posting; the location and link
    patterns are searched in the HTML that follows each title, up to the
    next title. When link_pattern is set, a title with no link is skipped
    (perk headings on the same page). Descriptions are the title only (a linked PDF is not
    fetched), so the title screen does the filtering. Full-list: the
    expiry pass snapshot-diffs it like an ATS board."""
    resp = requests.get(entry["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()
    html = resp.text
    titles = list(re.finditer(entry["title_pattern"], html, re.S | re.I))
    jobs: dict[tuple, Job] = {}
    for i, m in enumerate(titles):
        title = strip_html(m.group(1)).strip()
        if not title or len(title) > 120:
            continue
        chunk = html[m.end():titles[i + 1].start() if i + 1 < len(titles) else m.end() + 3000]
        location = ""
        if entry.get("location_pattern"):
            lm = re.search(entry["location_pattern"], chunk, re.S | re.I)
            if lm:
                location = strip_html(lm.group(1)).strip()
                location = re.sub(r"^(full|part)[ -]time\s*[-–:]?\s*", "", location, flags=re.I).strip()
        url = entry["url"]
        if entry.get("link_pattern"):
            km = re.search(entry["link_pattern"], chunk, re.S | re.I)
            if not km:
                continue  # a heading with no job link is page furniture, not a posting
            url = requests.compat.urljoin(entry["url"], km.group(1))
        job = Job(title=title, company=entry["company"], location=location, url=url,
                  source="page", description="", work_mode=infer_work_mode(title, location, ""))
        jobs[listing_key(job)] = job
    return list(jobs.values())


def fetch_smartrecruiters(entry: dict, terms: list[str]) -> list[Job]:
    """SmartRecruiters public postings API (NBCUniversal). Config:
    {"provider": "smartrecruiters", "company": "NBCUniversal",
     "company_id": "NBCUniversal3"} (the id in the company's
    careers.smartrecruiters.com URL). One search per term, then the
    posting detail call for the description. Keyword search, so expiry
    is age-based."""
    base = f"https://api.smartrecruiters.com/v1/companies/{entry['company_id']}/postings"
    jobs: dict[str, Job] = {}

    def search(term: str) -> None:
        resp = requests.get(base, params={"q": term, "limit": 100}, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
        results = payload.get("content", [])
        for p in results:
            pid = p.get("id")
            if not pid or pid in jobs:
                continue
            loc = p.get("location") or {}
            location = ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)
            desc = ""
            try:
                det = requests.get(f"{base}/{pid}", headers=HEADERS, timeout=30)
                if det.status_code == 200:
                    sections = (det.json().get("jobAd") or {}).get("sections") or {}
                    desc = strip_html(" ".join(v.get("text", "") for v in sections.values() if isinstance(v, dict)))
            except requests.RequestException:
                pass
            title = p.get("name", "").strip()
            jobs[pid] = Job(
                title=title, company=entry["company"], location=location,
                url=f"https://jobs.smartrecruiters.com/{entry['company_id']}/{pid}",
                source="smartrecruiters", description=desc,
                date_posted=(p.get("releasedDate") or "")[:10], pay=extract_pay(desc),
                work_mode=_mode((loc.get("remote") and "remote") or "", title, location, desc),
            )
        health.searched(label(entry), term, len(results), payload.get("totalFound"), limit=100)
        time.sleep(1)

    each_term(label(entry), terms, search, jobs)
    return list(jobs.values())


BREEZY_DESC = re.compile(r'<div class="description[^"]*">(.*?)</div>\s*</div>', re.S)


def fetch_breezy(entry: dict, terms: list[str]) -> list[Job]:
    """Breezy HR (Bitdeer). `{slug}.breezy.hr/json` is the complete board
    with no descriptions, so each posting's page is fetched for its
    description div. Config: {"provider": "breezy", "company": "...",
    "slug": "bitdeer", "max_details": 60}. Full list, so expiry
    snapshot-diffs it.

    A board of 128 postings costs ~140 s to fetch in full, four times a
    day, so descriptions are fetched only for the `max_details` most
    recently published (default 60); older postings come back title-only
    and were already scored with their description when they were new.
    """
    resp = requests.get(f"https://{entry['slug']}.breezy.hr/json", headers=HEADERS, timeout=30)
    resp.raise_for_status()
    items = sorted(resp.json(), key=lambda i: i.get("published_date") or "", reverse=True)
    budget = int(entry.get("max_details", 60))
    jobs = []
    for item in items:
        title = (item.get("name") or "").strip()
        url = item.get("url") or ""
        if not title or not url:
            continue
        loc = item.get("location") or {}
        location = loc.get("name") or ", ".join(
            x for x in (loc.get("city"), (loc.get("state") or {}).get("name"),
                        (loc.get("country") or {}).get("name")) if x)
        desc = ""
        if budget > 0:
            budget -= 1
            try:
                time.sleep(0.2)
                page = requests.get(url, headers=HEADERS, timeout=25)
                if page.status_code == 200:
                    m = BREEZY_DESC.search(page.text)
                    if m:
                        desc = strip_html(m.group(1))
            except requests.RequestException as e:
                log.debug("breezy detail fetch failed for %s: %s", url, e)
        remote = ((loc.get("remote_details") or {}).get("value") or "") if loc.get("is_remote") else ""
        jobs.append(Job(
            title=title, company=entry["company"], location=location, url=url,
            source="breezy", description=desc,
            date_posted=(item.get("published_date") or "")[:10],
            pay=(item.get("salary") or "").strip() or extract_pay(desc),
            work_mode=_mode(remote, title, location, desc),
        ))
    return jobs


PAYLOCITY_PAGE = "https://recruiting.paylocity.com/recruiting/jobs/All/{guid}"
PAYLOCITY_JOB = "https://recruiting.paylocity.com/Recruiting/Jobs/Details/{id}"


def fetch_paylocity(entry: dict, terms: list[str]) -> list[Job]:
    """Paylocity's hosted job board (EPC Power). The page carries the full
    list as JSON in `window.pageData`, with a short description each; the
    public feed endpoint answers with an empty list for this employer.
    Config: {"provider": "paylocity", "company": "EPC Power", "guid": ...},
    the id in the board's recruiting.paylocity.com/recruiting/jobs/All/ URL."""
    resp = requests.get(PAYLOCITY_PAGE.format(guid=entry["guid"]), headers=HEADERS, timeout=30)
    resp.raise_for_status()
    m = re.search(r"window\.pageData\s*=\s*(\{.*?\});\s*</script>", resp.text, re.S)
    if not m:
        raise ValueError("paylocity: no pageData on the board page")
    data = json.loads(m.group(1))
    if not isinstance(data.get("Jobs"), list):
        # A full-list board: a silent empty answer would close every posting.
        raise ValueError("paylocity: pageData has no Jobs list")
    jobs = []
    for j in data["Jobs"]:
        title = (j.get("JobTitle") or "").strip()
        if j.get("IsInternal") or not title or not j.get("JobId"):
            continue
        loc = j.get("JobLocation") or {}
        place = ", ".join(x for x in (loc.get("City"), loc.get("State")) if x)
        location = "Remote" if j.get("IsRemote") and not place else (place or j.get("LocationName") or "")
        desc = strip_html(j.get("Description") or "")
        jobs.append(Job(
            title=title, company=entry["company"], location=location,
            url=PAYLOCITY_JOB.format(id=j.get("JobId")), source="paylocity",
            description=desc, date_posted=(j.get("PublishedDate") or "")[:10],
            pay=extract_pay(desc),
            work_mode="remote" if j.get("IsRemote") else infer_work_mode(title, location, desc),
        ))
    return jobs


PAGES_PER_TERM = 2   # these three platforms serve ten results a page
PARADOX_MAX_PAGES = 6


def _embedded_json(html: str, marker: str):
    """The JSON value that follows `marker` in a page's inline script."""
    at = html.find(marker)
    if at < 0:
        raise ValueError(f"no {marker} in the page")
    start = min(i for i in (html.find("{", at), html.find("[", at)) if i >= 0)
    return json.JSONDecoder().raw_decode(html[start:])[0]


def _first_plus(places: list[str]) -> str:
    places = list(dict.fromkeys(p for p in places if p))   # sites repeat a place
    if not places:
        return ""
    return places[0] + (f" (+{len(places) - 1} more)" if len(places) > 1 else "")


def _in_country(place: str, country: str) -> bool:
    """Eightfold writes "Boise, Idaho, United States of America" or, at
    NVIDIA, "US, CA, Santa Clara"."""
    return country in place or (country == "United States" and place.startswith("US,"))


# Seconds to wait before asking an Eightfold site again after it refused
# the run's first search.
EIGHTFOLD_RETRY_WAIT = 60


def fetch_eightfold(entry: dict, terms: list[str]) -> list[Job]:
    """Eightfold career sites (NVIDIA, Micron, HP): the employer's own job
    search in front of Workday. `base` is the site, `domain` the employer's
    Eightfold domain ("nvidia.com"). Descriptions come one request each, so
    they stop for the run at the first refusal. `date_field` names
    the timestamp to read when a site's `postedTs` is one shared value
    (NVIDIA: "creationTs")."""
    base, domain = entry["base"].rstrip("/"), entry["domain"]
    country = entry.get("location", "United States")
    # `pages` reads deeper for an employer whose searches fill (NVIDIA:
    # 13 of 15 terms stopped at 20 of up to 594 results, 2026-12-19).
    pages = entry.get("pages", PAGES_PER_TERM)
    found: dict[str, dict] = {}
    waited = False

    def get(params: dict) -> requests.Response:
        """NVIDIA refused the run's first search with 429 in 2 of 4 runs
        (2026-12-17 to 21) and answered the next ones: a refusal before
        anything is found waits and asks once more, once a run."""
        nonlocal waited
        url = f"{base}/api/pcsx/search"
        resp = requests.get(url, headers=HEADERS, timeout=30, params=params)
        if resp.status_code == 429 and not found and not waited:
            waited = True
            log.warning("eightfold:%s: refused first search; retrying in %ds",
                        entry["company"], EIGHTFOLD_RETRY_WAIT)
            time.sleep(EIGHTFOLD_RETRY_WAIT)
            resp = requests.get(url, headers=HEADERS, timeout=30, params=params)
        return resp

    def search(term: str) -> None:
        read = 0
        for page in range(pages):
            resp = get({"domain": domain, "query": term, "start": page * 10,
                        "location": country})
            resp.raise_for_status()
            data = resp.json()["data"]
            positions = data["positions"]
            read += len(positions)
            for pos in positions:
                found.setdefault(str(pos["id"]), pos)
            time.sleep(0.5)
            if len(positions) < 10:
                break
        health.searched(label(entry), term, read, data.get("count"), limit=pages * 10)

    refused = each_term(label(entry), terms, search, found)
    jobs: dict[tuple, Job] = {}
    describe = not refused
    for pid, pos in found.items():
        desc = ""
        if describe:
          try:
            time.sleep(1)
            detail = requests.get(f"{base}/api/pcsx/position_details", headers=HEADERS, timeout=30,
                                  params={"position_id": pid, "domain": domain})
            if detail.status_code == 200:
                desc = strip_html((detail.json().get("data") or {}).get("jobDescription") or "")
            elif detail.status_code != 404:
                raise RuntimeError(f"HTTP {detail.status_code}")
          except (requests.RequestException, RuntimeError, ValueError) as e:
            # The positions are worth keeping without their descriptions.
            log.warning("eightfold:%s: descriptions stopped: %s", entry["company"], e)
            # Shown as partial: the rest go unread, and screen.described()
            # cannot protect a posting without its description.
            health.record(label(entry), ok=False, error=f"descriptions stopped: {e}")
            describe = False
        posted = pos.get(entry.get("date_field", "postedTs"))
        title = pos.get("name", "")
        # The searched country's sites first: the first is the one shown.
        places = pos.get("locations") or []
        location = _first_plus([p for p in places if _in_country(p, country)]
                               + [p for p in places if not _in_country(p, country)])
        job = Job(title=title, company=entry["company"], location=location,
                  url=f"{base}/careers/job/{pid}?domain={domain}", source="eightfold",
                  description=desc, pay=extract_pay(desc),
                  date_posted=(datetime.fromtimestamp(posted, tz=timezone.utc).strftime("%Y-%m-%d")
                               if posted else ""),
                  work_mode=_mode((pos.get("workLocationOption") or "").split("_")[0],
                                  title, location, desc))
        jobs[listing_key(job)] = job
    return list(jobs.values())


def fetch_paradox(entry: dict, terms: list[str]) -> list[Job]:
    """Paradox career sites (GE Vernova, Hitachi, Xcel Energy): the search
    page carries its results as JSON. The parameter is `keyword`; any other
    name is ignored and the site returns every job. No descriptions: those
    are a full page each. `country` ("US") keeps only the
    jobs, and the locations, in that country."""
    base, country = entry["base"].rstrip("/"), entry.get("country")
    jobs: dict[tuple, Job] = {}

    def search(term: str) -> None:
        kept = read = 0
        # The site ranks worldwide, so a country's share of a page can be
        # small: read on, within PARADOX_MAX_PAGES, until the term has as
        # many in-country results as an unfiltered search would give.
        for page in range(1, (PARADOX_MAX_PAGES if country else PAGES_PER_TERM) + 1):
            url = f"{base}/jobs" + (f"/page/{page}" if page > 1 else "")
            resp = requests.get(url, headers=HEADERS, timeout=30, params={"keyword": term})
            resp.raise_for_status()
            search = _embedded_json(resp.text, "window.__PRELOAD_STATE__")["jobSearch"]
            results = search["jobs"]
            read += len(results)
            for j in results:
                locs = j.get("locations") or []
                if country and not any(loc.get("countryAbbr") == country for loc in locs):
                    continue
                kept += 1
                places = [", ".join(x for x in (loc.get("cityStateAbbr"), loc.get("countryAbbr")) if x)
                          for loc in locs if not country or loc.get("countryAbbr") == country]
                title, location = j.get("title", ""), _first_plus(places)
                job = Job(title=title, company=entry["company"], location=location,
                          url=f"{base}/{(j.get('originalURL') or '').lstrip('/')}", source="paradox",
                          work_mode="remote" if j.get("isRemote") else infer_work_mode(title, location, ""))
                jobs[listing_key(job)] = job
            time.sleep(0.5)
            # A page past the end answers with the whole unfiltered list,
            # so the site's own total decides when to stop.
            if page * 10 >= (search.get("totalJob") or 0) or kept >= PAGES_PER_TERM * 10:
                break
        health.searched(label(entry), term, read, search.get("totalJob"), limit=10)

    each_term(label(entry), terms, search, jobs)
    return list(jobs.values())


def fetch_phenom(entry: dict, terms: list[str]) -> list[Job]:
    """Phenom career sites (ABB, QTS). `base` includes the region and
    language ("https://careers.abb/global/en"). The description is the
    site's own teaser, a few sentences. `country` ("United States of
    America") keeps only the jobs, and the locations, in that country."""
    base, country = entry["base"].rstrip("/"), entry.get("country")
    jobs: dict[tuple, Job] = {}

    def search(term: str) -> None:
        read = 0
        for page in range(PAGES_PER_TERM):
            resp = requests.get(f"{base}/search-results", headers=HEADERS, timeout=30,
                                params={"keywords": term, "from": page * 10})
            resp.raise_for_status()
            # With the colon: the name alone also appears in a later list.
            search = _embedded_json(resp.text, '"eagerLoadRefineSearch":')
            if search.get("status") != 200 or "data" not in search:
                raise ValueError(f"phenom search answered status {search.get('status')}")
            results = (search["data"] or {}).get("jobs") or []
            read += len(results)
            for j in results:
                title = j.get("title", "")
                # Each place ends with its country when there are several;
                # a single place is "City, State" with the country apart.
                places = j.get("multi_location") or [
                    ", ".join(x for x in (j.get("cityState") or j.get("location"), j.get("country")) if x)]
                if country:
                    # Some sites name the country in each place, some only
                    # in the job's own field.
                    inside = [p for p in places if p.endswith(country)]
                    if not inside and j.get("country") != country:
                        continue
                    places = inside or places
                location = _first_plus(places)
                desc = j.get("descriptionTeaser") or ""
                job = Job(title=title, company=entry["company"], location=location,
                          url=f"{base}/job/{j.get('jobId')}", source="phenom", description=desc,
                          date_posted=(j.get("postedDate") or "")[:10],
                          work_mode=infer_work_mode(title, location, desc))
                jobs[listing_key(job)] = job
            time.sleep(0.5)
            if len(results) < 10:
                break
        health.searched(label(entry), term, read, search.get("totalHits"), limit=PAGES_PER_TERM * 10)

    each_term(label(entry), terms, search, jobs)
    return list(jobs.values())


ORACLE_PAGE = 25   # the most Oracle Recruiting returns per request
ORACLE_MAX_PAGES = 4


def _oracle_places(r: dict) -> list[tuple[str, str]]:
    """(place, country code) for the primary and every secondary location."""
    return [(r.get("PrimaryLocation") or "", r.get("PrimaryLocationCountry") or "")] + [
        (x.get("Name") or "", x.get("CountryCode") or "") for x in r.get("secondaryLocations") or []]


def _oracle_countries(r: dict) -> set[str]:
    return {c for _, c in _oracle_places(r)}
ORACLE_API = "/hcmRestApi/resources/latest/"


def _oracle_get(host: str, resource: str, finder: str) -> dict:
    """Oracle's finder takes ';' and ',' literally, so the URL is built by
    hand; only the values inside it are quoted."""
    resp = requests.get(f"{host}{ORACLE_API}{resource}?onlyData=true&expand=all&finder={finder}",
                        headers={**HEADERS, "Accept": "application/json"}, timeout=30)
    resp.raise_for_status()
    items = resp.json().get("items") or []
    return items[0] if items else {}


def oracle_job_url(host: str, site: str, rid: str) -> str:
    return f"{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}"


def fetch_oracle(entry: dict, terms: list[str]) -> list[Job]:
    """Oracle Recruiting Cloud sites (Vertiv on 2026-12-18: Indeed's company
    search stopped at 50 and missed a Sr. Product Manager, Data Center
    Infrastructure the site listed). The keyword search wants every word
    of the term somewhere in the full text, quoted or not, so totals run
    to thousands and every search reads as cut; ranked by relevance, the
    first pages hold the titles that match it best. `country` ("US") keeps
    only postings with a place in it, and lists those places first."""
    host, site = entry["host"].rstrip("/"), entry["site"]
    country = entry.get("country")
    found: dict[str, dict] = {}

    def search(term: str) -> None:
        kept = read = 0
        # Ranked worldwide, so a page can be mostly other countries: read
        # on, within ORACLE_MAX_PAGES, until the term has a page's worth kept.
        for page in range(ORACLE_MAX_PAGES):
            data = _oracle_get(host, "recruitingCEJobRequisitions",
                               f"findReqs;siteNumber={site},keyword={quote(term)},"
                               f"limit={ORACLE_PAGE},offset={page * ORACLE_PAGE},sortBy=RELEVANCY")
            reqs = data.get("requisitionList") or []
            read += len(reqs)
            for r in reqs:
                if not country or country in _oracle_countries(r):
                    kept += 1
                    found.setdefault(str(r["Id"]), r)
            time.sleep(0.5)
            if len(reqs) < ORACLE_PAGE or kept >= ORACLE_PAGE:
                break
        health.searched(label(entry), term, read, data.get("TotalJobsCount"), limit=ORACLE_PAGE)

    refused = each_term(label(entry), terms, search, found)
    jobs: dict[tuple, Job] = {}
    describe = not refused
    for rid, r in found.items():
        desc = r.get("ShortDescriptionStr") or ""
        if describe:
            try:
                time.sleep(0.5)
                d = _oracle_get(host, "recruitingCEJobRequisitionDetails",
                                f'ById;Id=%22{rid}%22,siteNumber={site}')
                full = " ".join(strip_html(d.get(k) or "") for k in (
                    "ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                    "ExternalQualificationsStr", "CorporateDescriptionStr")).strip()
                desc = full or desc
            except (requests.RequestException, ValueError) as e:
                log.warning("oracle:%s: descriptions stopped: %s", entry["company"], e)
                describe = False
        title = r.get("Title", "")
        places = _oracle_places(r)
        location = _first_plus([p for p, c in places if p and (not country or c == country)]
                               + [p for p, c in places if p and country and c != country])
        # A "(Remote)" title outranks the site's field, often left at On-Site.
        remote = re.search(r"\bremote\b", f"{title} {location}", re.I)
        job = Job(title=title, company=entry["company"], location=location,
                  url=oracle_job_url(host, site, rid), source="oracle", description=desc,
                  pay=extract_pay(desc), date_posted=(r.get("PostedDate") or "")[:10],
                  work_mode="remote" if remote else _mode(
                      (r.get("WorkplaceType") or "").lower().replace("-", " "), title, location, desc))
        jobs[listing_key(job)] = job
    return list(jobs.values())


ICIMS_PAGES = 3          # iCIMS lists 20 a page; the first pages rank best
ICIMS_DESCRIBE_MAX = 100 # job pages read per run; postings past it wait for a later run
_ICIMS_LINK = re.compile(r'href="((?:https?://[^"/]+)?/jobs/(\d+)/[^"/?]+/job)[^"]*"', re.I)
PAGE_FAILURES_FATAL = 3  # this many job pages unread, and none read, fails the source


def _icims_posting(html: str) -> dict:
    """The schema.org JobPosting a job page embeds, or {}."""
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            if isinstance(d, dict) and d.get("@type") == "JobPosting":
                return d
    return {}


def _text(x) -> str:
    """A schema.org value as text: a string, or a Thing's name."""
    if isinstance(x, str):
        return x
    if isinstance(x, dict):
        return x.get("name") if isinstance(x.get("name"), str) else ""
    return ""


def _icims_place(posting: dict) -> str:
    """The posting's places. schema.org allows a place, its address and
    the country to be text or objects, one or a list."""
    places = posting.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    out = []
    for p in places:
        if isinstance(p, str):
            out.append(p)
            continue
        a = p.get("address") if isinstance(p, dict) else None
        if isinstance(a, str):
            out.append(a)
        elif isinstance(a, dict):
            out.append(", ".join(x for x in (_text(a.get("addressLocality")), _text(a.get("addressRegion")),
                                              _text(a.get("addressCountry"))) if x))
    return _first_plus([p.strip() for p in out if p and p.strip()])


def _posting_countries(posting: dict) -> set[str]:
    places = posting.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    out = set()
    for p in places:
        a = p.get("address") if isinstance(p, dict) else None
        if isinstance(a, dict) and _text(a.get("addressCountry")):
            out.add(_text(a.get("addressCountry")).strip().upper())
    return out


_US_COUNTRY = {"US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA", "U.S."}


def _posting_in(country: str | None, posting: dict, location: str) -> bool:
    """Whether a posting is in `country` (only "US" is supported). The
    JobPosting's addressCountry decides when given; else the place text."""
    if country != "US":
        return True
    named = _posting_countries(posting)
    if named:
        return bool(named & _US_COUNTRY)
    return bool(_US_PLACE.search(location))


def _clean_page(html: str) -> str:
    """A job page without scripts, styles, header, nav, footer and forms:
    those hold the site's search filters and country picker."""
    html = re.sub(r"<(script|style|header|nav|footer|form)\b[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    return html


class _PageReads:
    """Counts job pages read and unread, so a site that serves its search
    but refuses every job page fails the source instead of reporting an
    empty one."""
    def __init__(self, source: str):
        self.source, self.ok, self.failed = source, 0, 0

    def get(self, url: str, **kw):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30, **kw)
            resp.raise_for_status()
            self.ok += 1
            time.sleep(0.5)
            return resp
        except requests.RequestException as e:
            self.failed += 1
            log.warning("%s: job page %s unread: %s", self.source, url, e)
            return None

    def check(self) -> None:
        if self.failed >= PAGE_FAILURES_FATAL and not self.ok:
            raise RuntimeError(f"all {self.failed} job pages unread")
        if self.failed:
            log.warning("%s: %d of %d job pages unread", self.source, self.failed, self.ok + self.failed)


def fetch_icims(entry: dict, terms: list[str]) -> list[Job]:
    """iCIMS careers sites (Delta Electronics Americas, audit 2026-12-19:
    its solid-state transformer and microgrid roles reached the board only
    when an aggregator copied them). The search page's iframe view
    (in_iframe=1) lists 20 postings a page as links to /jobs/<id>/<slug>/job;
    each job page embeds a schema.org JobPosting with the title, place and
    full description. `country` ("US") keeps only postings in that country.
    Config: {"provider": "icims", "company": ...,
    "base": "https://careers-delta-americas.icims.com", "country": "US"}."""
    base = entry["base"].rstrip("/")
    found: dict[str, str] = {}   # posting id: job page URL

    def search(term: str) -> None:
        read = 0
        for page in range(ICIMS_PAGES):
            resp = requests.get(f"{base}/jobs/search", headers=HEADERS, timeout=30,
                                params={"ss": 1, "searchKeyword": term, "in_iframe": 1, "pr": page})
            resp.raise_for_status()
            ids = {}
            for m in _ICIMS_LINK.finditer(resp.text):
                ids.setdefault(m.group(2), requests.compat.urljoin(base + "/", m.group(1)))
            read += len(ids)
            for pid, url in ids.items():
                found.setdefault(pid, url)
            time.sleep(1)
            if len(ids) < 20:
                break
        health.searched(label(entry), term, read, None, limit=20 * ICIMS_PAGES)

    each_term(label(entry), terms, search, found)
    if len(found) > ICIMS_DESCRIBE_MAX:
        # No stub records from the URL alone: a stub's title and place
        # differ from the full page's, so it would come back as a new role.
        log.warning("%s: %d postings found, %d read this run", label(entry), len(found), ICIMS_DESCRIBE_MAX)
    reads = _PageReads(label(entry))
    jobs: dict[tuple, Job] = {}
    for pid, url in list(found.items())[:ICIMS_DESCRIBE_MAX]:
        resp = reads.get(url, params={"in_iframe": 1})
        if resp is None:
            continue
        try:
            posting = _icims_posting(resp.text)
            title = strip_html(_text(posting.get("title"))) or \
                unquote(url.rsplit("/", 2)[-2]).replace("-", " ").title()
            desc = strip_html(_text(posting.get("description")))
            location = _icims_place(posting)
            if not _posting_in(entry.get("country"), posting, location):
                continue
            job = Job(title=title, company=entry["company"], location=location, url=url,
                      source="icims", description=desc, pay=extract_pay(desc),
                      date_posted=_text(posting.get("datePosted"))[:10],
                      work_mode=infer_work_mode(title, location, desc))
        except Exception as e:  # noqa: BLE001 - one odd page must not cost the source
            log.warning("%s: job page %s skipped: %s", label(entry), url, e)
            continue
        jobs[listing_key(job)] = job
    reads.check()
    return list(jobs.values())


AVATURE_PAGES = 3
AVATURE_PAGE_SIZE = 20
AVATURE_PER_TERM = 8     # postings kept per term, so every term gets its share
AVATURE_READS_PER_TERM = 20  # job pages read per term at most (global sites: most are dropped)
_AVATURE_LINK = re.compile(r'href="((?:https?://[^"/]+)?/[a-z]{2}_[A-Z]{2}/[^"/]+/FolderDetail/([^"/]+)/(\d+))"', re.I)
_US_STATES = ("Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|"
              "Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|"
              "Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|"
              "New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|"
              "Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|"
              "Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|District of Columbia")
_US_CODES = ("AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|"
             "NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC")
# "City, ST" alone: every code but DE and IN, which are also Germany and India.
_US_CODES_ALONE = "|".join(c for c in _US_CODES.split("|") if c not in ("DE", "IN"))
# A US place in a location field: "Andover, Massachusetts, United States",
# "San Jose, CA, US", "Houston, TX", "Austin, Texas", "U.S. Remote",
# "US-NC-Morrisville". Not "Berlin, DE", "Mumbai, IN", "Toronto, ON, CA",
# "Tbilisi, Georgia".
_US_PLACE = re.compile(rf"\b(United States|USA)\b|U\.S\.(?!\w)|,\s*US\b"
                       rf"|(?<!Tbilisi, )(?<!Batumi, )\b({_US_STATES})\b"
                       rf"|,\s*({_US_CODES})\s+\d{{5}}\b|\bUS-({_US_CODES})\b|^US\b"
                       rf"|^[^,]+,\s*({_US_CODES_ALONE})\s*$")


_AVATURE_FIELD_OPEN = re.compile(r'<div class="article__content__view__field\b([^"]*)">\s*'
                                 r'<div class="article__content__view__field__value">', re.I)
_DIV_TAG = re.compile(r"<(/?)div\b[^>]*>", re.I)


def _avature_values(html: str, cls: str) -> list[str]:
    """The inner HTML of each job-page field whose class list has `cls`,
    nested <div>s and all."""
    out = []
    for m in _AVATURE_FIELD_OPEN.finditer(html):
        if cls not in m.group(1).split():
            continue
        depth, start = 1, m.end()
        for t in _DIV_TAG.finditer(html, start):
            depth += -1 if t.group(1) else 1
            if depth == 0:
                out.append(html[start:t.start()])
                break
    return out


def _avature_place(html: str) -> str:
    """"Orlando, Florida, United States" from a job page's
    "posting-location" fields (country, then region, then city), with any
    "additional-posting-locations" as "(+N more)"."""
    main = ", ".join(reversed([v for v in (strip_html(x).strip() for x in
                                           _avature_values(html, "posting-location")) if v]))
    more = []
    for block in _avature_values(html, "additional-posting-locations"):
        for group in re.findall(r'<ul class="MultipleDataSetFields">(.*?)</ul>', block, re.S):
            vals = [strip_html(v).strip() for v in
                    re.findall(r'class="MultipleDataSetFieldValue">(.*?)</span>', group, re.S)]
            more.append(", ".join(reversed([v for v in vals if v])))
    return _first_plus([main] + more)


def _avature_text(html: str) -> str:
    """A job page's description: its rich-text fields."""
    return "\n".join(strip_html(v).strip() for v in _avature_values(html, "field--rich-text")).strip()


def fetch_avature(entry: dict, terms: list[str]) -> list[Job]:
    """Avature careers sites (Omterra, formerly Siemens Energy and Siemens
    Gamesa, audit 2026-12-19: it posts nothing on Indeed). The search page
    <portal>/Jobs?search=<term>&folderOffset=<n> lists 20 postings a page
    as links to /<locale>/<portal>/FolderDetail/<slug>/<id>; each job page
    is read for its description and place (its JobPosting carries only the
    title and date; the place is in "posting-location" fields, checked live
    2026-12-19). `params` adds the site's own search filters, such as its
    country field. `country` ("US") keeps only postings in that country; on
    a global site most results are elsewhere, so a term reads job pages
    until AVATURE_PER_TERM are kept (or AVATURE_READS_PER_TERM are read).
    Config: {"provider": "avature", "company": ...,
    "base": "https://jobs.omterra.com", "portal": "en_US/jobs",
    "params": {"29454": "1899100"}, "country": "US"}."""
    base = entry["base"].rstrip("/")
    portal = entry.get("portal", "en_US/jobs").strip("/")
    country = entry.get("country")
    size = int(entry.get("page_size", AVATURE_PAGE_SIZE))   # postings a search page lists
    seen: set[str] = set()
    jobs: dict[tuple, Job] = {}
    reads = _PageReads(label(entry))

    def read(pid: str, url: str, slug: str) -> Job | None:
        resp = reads.get(url)
        if resp is None:
            return None
        try:
            posting = _icims_posting(resp.text)   # schema.org JobPosting, when the site embeds one
            html = _clean_page(resp.text)
            location = _icims_place(posting) or _avature_place(html)
            if not location:
                # No JobPosting: the text after the posting's "Location" label.
                lines = re.sub(r"<[^>]+>", "\n", html)
                lm = re.search(r"\bLocations?\b[ \t]*:?\s*([^\n]{3,120})", lines)
                location = strip_html(lm.group(1)).strip() if lm else ""
            if not _posting_in(country, posting, location):
                return None
            title = strip_html(_text(posting.get("title"))) or unquote(slug).replace("-", " ")
            desc = strip_html(_text(posting.get("description"))) or _avature_text(html) \
                or strip_html(html)[:8000]
            return Job(title=title, company=entry["company"], location=location or country or "",
                       url=url, source="avature", description=desc, pay=extract_pay(desc),
                       date_posted=_text(posting.get("datePosted"))[:10],
                       work_mode=infer_work_mode(title, location, desc))
        except Exception as e:  # noqa: BLE001 - one odd page must not cost the source
            log.warning("%s: job page %s skipped: %s", label(entry), url, e)
            return None

    def search(term: str) -> None:
        listed, kept, opened = 0, 0, 0
        term_ids: set[str] = set()
        for page in range(AVATURE_PAGES):
            resp = requests.get(f"{base}/{portal}/Jobs", headers=HEADERS, timeout=30,
                                params={**entry.get("params", {}), "search": term,
                                        "folderOffset": page * size})
            resp.raise_for_status()
            ids = {}
            for m in _AVATURE_LINK.finditer(resp.text):
                ids.setdefault(m.group(3), (requests.compat.urljoin(base + "/", m.group(1)), m.group(2)))
            fresh = ids.keys() - term_ids   # a site that ignores the offset repeats page 1
            term_ids.update(ids)
            listed += len(fresh)
            time.sleep(1)
            for pid, (url, slug) in ids.items():
                if pid in seen or kept >= AVATURE_PER_TERM or opened >= AVATURE_READS_PER_TERM:
                    continue
                seen.add(pid)
                opened += 1
                job = read(pid, url, slug)
                if job:
                    jobs[listing_key(job)] = job
                    kept += 1
            if not fresh or kept >= AVATURE_PER_TERM or opened >= AVATURE_READS_PER_TERM:
                break
        health.searched(label(entry), term, listed, None, limit=size * AVATURE_PAGES)

    each_term(label(entry), terms, search, seen)
    reads.check()
    return list(jobs.values())


PROVIDERS = {
    "eightfold": fetch_eightfold,
    "paradox": fetch_paradox,
    "phenom": fetch_phenom,
    "oracle": fetch_oracle,
    "icims": fetch_icims,
    "avature": fetch_avature,
    "paylocity": fetch_paylocity,
    "radancy": fetch_radancy,
    "hibob": fetch_hibob,
    "adp": fetch_adp,
    "jibe": fetch_jibe,
    "page": fetch_page,
    "smartrecruiters": fetch_smartrecruiters,
    "breezy": fetch_breezy,
}


def fetch(config: dict) -> list[Job]:
    out: list[Job] = []
    for entry in config.get("career_sites", []):
        name = label(entry)
        try:
            got = PROVIDERS[entry["provider"]](entry, entry.get("terms") or config["search_terms"])
            out.extend(got)
            log.info("%s: %d postings", name, len(got))
            health.finished(name, len(got))
        except Exception as e:  # noqa: BLE001 - per-source isolation by design
            log.warning("SOURCE FAILURE %s: %s", name, e)
            health.record(name, ok=False, error=e)
        time.sleep(1)
    return out
