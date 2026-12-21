"""Direct fetchers for hyperscaler career sites (undocumented JSON endpoints).

These break when the sites redesign. Each fetcher keeps its URL/params at the
top so they're easy to update — see README "Fixing a broken fetcher" for the
DevTools workflow. Verified working 2026-08:

- Microsoft: Eightfold-powered site at apply.careers.microsoft.com
  (the old gcsservices.careers.microsoft.com host is dead — stale cert).
  Search results carry no descriptions; those of new roles are fetched.
- Amazon: classic amazon.jobs search.json.
- Google: server-rendered careers page; job data lives in the second
  AF_initDataCallback ('ds:1') script blob.
- Meta: disabled — metacareers.com returns 400 to datacenter IPs and its
  GraphQL API needs session tokens. Confirmed again on a GitHub Actions
  runner 2026-09-18: every search term 400s. Enable in config to try anyway.
"""
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from .. import filters, health, screen, state
from ..models import Job
from ..util import HEADERS, extract_pay, infer_work_mode, strip_html

log = logging.getLogger(__name__)

MICROSOFT_URL = "https://apply.careers.microsoft.com/api/pcsx/search"
AMAZON_URL = "https://www.amazon.jobs/en/search.json"
GOOGLE_URL = "https://www.google.com/about/careers/applications/jobs/results/"
META_URL = "https://www.metacareers.com/jobs"
RESULTS_PER_TERM = 20


MICROSOFT_JOB_URL = "https://apply.careers.microsoft.com/api/apply/v2/jobs/{pid}"
# Pilot (issue 399, approved 2026-12-16): do the pages after the first hold
# good roles? Each run reads page one of every phrase and one deeper page,
# 2 to 5 in turn, and spends what is left on descriptions of new roles.
# MICROSOFT_BUDGET covers this fetch, retries included, and is below what it
# sent before: every result's description was fetched again each run, though
# 13 of some 1,000 results in two weeks were new. (expiry.py's checks of
# open roles come on top, as before.) After PILOT_RUNS runs that read their
# deeper pages, or PILOT_TRIES runs in all, only page one is read, until the
# results set a cutoff.
MICROSOFT_BUDGET = 24
MICROSOFT_PAUSE = 3
MICROSOFT_PAGE = 10   # it serves ten whatever "num" asks for
PILOT_FILE = Path("state/microsoft_pilot.json")
PILOT_RUNS = 5
PILOT_TRIES = 15
PILOT_PAGES = (2, 3, 4, 5)
DESCRIPTION_TRIES = 3   # then not again for DESCRIPTION_REST days
DESCRIPTION_REST = 30
# Set when Microsoft kept refusing this run, so expiry.py asks nothing more.
microsoft_refusing = False


class _Microsoft:
    """One run's requests to Microsoft: paced, counted, and ended for good
    when it keeps refusing."""

    def __init__(self):
        self.sent = self.refused = self.in_a_row = 0
        self.stopped = False

    def get(self, url: str, **kw):
        """The answer, or None once the budget is spent or Microsoft keeps
        refusing. A refusal is retried once, after the wait it asks for."""
        for retry in (False, True):
            if self.stopped or self.sent >= MICROSOFT_BUDGET:
                return None
            time.sleep(MICROSOFT_PAUSE)
            self.sent += 1
            resp = requests.get(url, headers=HEADERS, timeout=30, **kw)
            if resp.status_code not in (403, 429):
                self.in_a_row = 0
                resp.raise_for_status()
                return resp
            self.refused += 1
            asked = str(resp.headers.get("Retry-After") or "")
            wait = int(asked) if asked.isdigit() else 30
            if retry or wait > 120 or self.sent >= MICROSOFT_BUDGET:
                break
            log.info("microsoft refused a request; waiting %ds", wait)
            time.sleep(wait)
        self.in_a_row += 1
        self.stopped = self.in_a_row >= 2 or wait > 120
        resp.raise_for_status()


def _microsoft_job(pos: dict) -> Job:
    locations = pos.get("locations") or [""]
    # positionUrl comes back as a relative path (/careers/job/<id>)
    url = pos.get("positionUrl") or f"/careers/job/{pos['id']}"
    if url.startswith("/"):
        url = "https://apply.careers.microsoft.com" + url
    posted = pos.get("postedTs")
    return Job(
        title=pos.get("name", ""),
        company="Microsoft",
        location=locations[0] + (f" (+{len(locations) - 1} more)" if len(locations) > 1 else ""),
        url=url,
        source="microsoft",
        description="",
        date_posted=datetime.fromtimestamp(posted, tz=timezone.utc).strftime("%Y-%m-%d") if posted else "",
        work_mode=pos.get("workLocationOption") or "",
    )


def _load_pilot() -> dict:
    if PILOT_FILE.exists():
        return json.loads(PILOT_FILE.read_text(encoding="utf-8"))
    return {"turn": 0, "runs": [], "names": {}, "described": [], "unread": {}}


def _wants_description(jobs: dict[str, Job], config: dict, pilot: dict) -> list[str]:
    """Ids of the roles whose description can still change something, best
    chance first: tracked ones without a score or flagged for another, then
    new ones whose title passes the keyword filter or could be rescued,
    then the rest. A role the title screen dropped unread stays in line: its
    text can still pass the keyword filter. Scored, excluded and already
    read roles are left out."""
    described = set(pilot["described"])
    rested = (datetime.now(timezone.utc) - timedelta(days=DESCRIPTION_REST)).strftime("%Y-%m-%d")
    resting = {pid for pid, (n, last) in pilot["unread"].items() if n >= DESCRIPTION_TRIES and last > rested}
    seen = state.load()
    tracked, dropped = state.Tracked(seen), screen.load()
    monitored = screen._monitored(config)
    ranked = []
    for pid, job in jobs.items():
        if pid in resting or filters.is_excluded(job, config["title_exclusions"]):
            continue
        rec = tracked.same_posting(job)
        if rec is not None:
            if (rec.get("rescore") or "score" not in rec) and state.may_rescore(rec):
                ranked.append((0, pid))
        elif pid not in described:
            likely = filters.apply_filters([job], config) or filters.rescue_signal(job.title, config)
            # A protected title goes to the scorer whatever the screen said
            # before (screen.protected), so it needs its description first.
            if job.job_id in dropped and not screen.protected(job, config, monitored):
                rank = 3
            else:
                rank = 1 if likely else 2
            ranked.append((rank, pid))
    return [pid for _, pid in sorted(ranked, key=lambda r: r[0])]


def fetch_microsoft(terms: list[str], config: dict) -> list[Job]:
    """Every phrase's first page before any deeper page, and every search
    before any description, so a refusal costs the least valuable requests."""
    global microsoft_refusing
    pilot = _load_pilot()
    # A run Microsoft cut short repeats its depth.
    n = sum(r["counts"] for r in pilot["runs"])
    depth = (PILOT_PAGES[n % len(PILOT_PAGES)]
             if n < PILOT_RUNS and len(pilot["runs"]) < PILOT_TRIES else None)
    # Another phrase first each run: refusals fall on the last ones.
    first = pilot["turn"] % max(1, len(terms))
    terms = terms[first:] + terms[:first]
    site, log_rows = _Microsoft(), []
    jobs: dict[str, Job] = {}
    read: dict[str, int] = {}
    total: dict[str, int] = {}

    def page(term: str, number: int) -> bool:
        row = {"term": term, "page": number, "ids": []}
        try:
            resp = site.get(MICROSOFT_URL, params={
                "domain": "microsoft.com", "query": term, "location": "United States",
                "start": (number - 1) * MICROSOFT_PAGE})
            if resp is None:
                if number == 1:
                    health.record("microsoft", ok=False, error="request budget spent")
                return False
            data = resp.json()["data"]
            found = {str(p["id"]): _microsoft_job(p) for p in data["positions"]}
        except Exception as e:  # noqa: BLE001 - one search must not cost the others
            row["error"] = str(e)[:80]
            log_rows.append(row)
            log.warning("SOURCE FAILURE microsoft / %r page %d: %s", term, number, e)
            if number == 1:
                health.record("microsoft", ok=False, error=e)
            return False
        for pid, job in found.items():
            jobs.setdefault(pid, job)
        read[term] = read.get(term, 0) + len(found)
        total[term] = data.get("count")
        log_rows.append({**row, "ids": list(found), "total": total[term]})
        if number == 1:
            health.record("microsoft", ok=True, count=len(found))
        return True

    for i, term in enumerate(terms):
        page(term, 1)
        if site.stopped:
            if left := len(terms) - i - 1:
                health.record("microsoft", ok=False, error="stopped after repeated refusals", tried=left)
            break
    deep = [t for t in terms if (total.get(t) or 0) > (depth - 1) * MICROSOFT_PAGE] if depth else []
    deep_read = sum([page(term, depth) for term in deep])
    for term, count in read.items():
        health.searched("microsoft", term, count, total[term], limit=MICROSOFT_PAGE)

    described, unread = [], []
    for pid in _wants_description(jobs, config, pilot):
        try:
            resp = site.get(MICROSOFT_JOB_URL.format(pid=pid), params={"domain": "microsoft.com"})
            if resp is None:
                break
            desc = strip_html(resp.json().get("job_description", ""))
        except Exception as e:  # noqa: BLE001 - the role is worth keeping without it
            log.debug("microsoft description fetch failed for %s: %s", pid, e)
            desc = ""
            if getattr(getattr(e, "response", None), "status_code", 0) in (403, 429):
                continue   # says nothing about the role
        if not desc:
            unread.append(pid)
            continue
        jobs[pid].description, jobs[pid].pay = desc, extract_pay(desc)
        described.append(pid)

    if unread and not described:
        log.warning("microsoft: none of %d descriptions could be read", len(unread))
    else:   # otherwise the fault is Microsoft's, not the role's
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for pid in unread:
            pilot["unread"][pid] = [pilot["unread"].get(pid, [0])[0] + 1, today]

    log.info("microsoft: %d roles from %d searches, %d descriptions, %d of %d requests, %d refused%s",
             len(jobs), len(log_rows), len(described), site.sent, MICROSOFT_BUDGET, site.refused,
             "; stopped" if site.stopped else "")
    microsoft_refusing = site.stopped
    pilot["turn"] += 1
    if depth:
        pilot["runs"].append({
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), "depth": depth,
            "counts": bool(read) and 2 * deep_read >= len(deep),
            "requests": site.sent, "refused": site.refused, "stopped": site.stopped,
            "descriptions": len(described), "searches": log_rows})
        pilot["names"].update({pid: j.title for pid, j in jobs.items()})
    pilot["described"] = sorted(set(pilot["described"]) | set(described))
    PILOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    PILOT_FILE.write_text(json.dumps(pilot, indent=1) + "\n", encoding="utf-8")
    return list(jobs.values())


def _iso_date(text: str) -> str:
    """Amazon dates arrive as 'July  3, 2026' — normalize to ISO."""
    if not text:
        return ""
    try:
        return datetime.strptime(re.sub(r"\s+", " ", text.strip()),
                                 "%B %d, %Y").strftime("%Y-%m-%d")
    except ValueError:
        return text


def fetch_amazon(term: str) -> list[Job]:
    resp = requests.get(AMAZON_URL, headers=HEADERS, timeout=30, params={
        "base_query": term,
        "result_limit": RESULTS_PER_TERM,
        "offset": 0,
        "normalized_country_code[]": "USA",
    })
    resp.raise_for_status()
    jobs = []
    data = resp.json()
    results = data.get("jobs") or []
    health.searched("amazon", term, len(results), data.get("hits"), limit=RESULTS_PER_TERM)
    for j in results:
        desc = strip_html(
            (j.get("description") or j.get("description_short") or "")
            + " " + (j.get("basic_qualifications") or "")
        )
        title = j.get("title", "")
        location = j.get("normalized_location") or j.get("location", "")
        jobs.append(Job(
            title=title,
            company="Amazon",
            location=location,
            url="https://www.amazon.jobs" + j.get("job_path", ""),
            source="amazon",
            description=desc,
            date_posted=_iso_date(j.get("posted_date", "")),
            pay=extract_pay(desc),
            work_mode=infer_work_mode(title, location, desc),
        ))
    return jobs


def fetch_google(term: str) -> list[Job]:
    resp = requests.get(GOOGLE_URL, headers=HEADERS, timeout=30, params={
        "q": f'"{term}"',
        "location": "United States",
    })
    resp.raise_for_status()
    # Job list lives in the AF_initDataCallback blob keyed 'ds:1'. Each entry:
    # [id, title, apply_url, [_, responsibilities_html], [_, quals_html],
    #  _, _, company, _, [[location, ...], ...], ...]
    # The blob is [entries, _, total, page size].
    jobs = []
    for blob in re.findall(r"AF_initDataCallback\((\{.*?\})\);", resp.text, re.S):
        if "'ds:1'" not in blob and '"ds:1"' not in blob:
            continue
        m = re.search(r"data:(\[.*\]), sideChannel", blob, re.S)
        if not m:
            continue
        data = json.loads(m.group(1))
        health.searched("google", term, len(data[0] or []),
                        data[2] if len(data) > 2 else None, limit=20)
        for entry in data[0] or []:
            try:
                locations = ", ".join(loc[0] for loc in (entry[9] or [])[:3])
                desc = strip_html(str((entry[3] or [None, ""])[1]) + " " + str((entry[4] or [None, ""])[1]))
                title = str(entry[1])
                # Canonical URLs are /{id}-{title-slug}; Google's client-side
                # router can break on slugless forms even though the server
                # returns content for them.
                slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
                jobs.append(Job(
                    title=title,
                    company=str(entry[7] or "Google"),
                    location=locations,
                    url=f"https://www.google.com/about/careers/applications/jobs/results/{entry[0]}-{slug}",
                    source="google-careers",
                    description=desc,
                    pay=extract_pay(desc),
                    work_mode=infer_work_mode(title, locations, desc),
                ))
            except (IndexError, TypeError) as e:
                log.debug("google entry parse skip: %s", e)
    return jobs


def fetch_meta(term: str) -> list[Job]:
    resp = requests.get(META_URL, headers=HEADERS, timeout=30, params={"q": term})
    resp.raise_for_status()
    # Best effort: job cards appear as {"id":"...","title":"..."} pairs in
    # embedded script JSON on the search page.
    jobs = []
    for job_id, title in set(re.findall(r'\{"id":"(\d+)","title":"([^"]+)"', resp.text)):
        jobs.append(Job(
            title=title,
            company="Meta",
            location="",
            url=f"https://www.metacareers.com/jobs/{job_id}",
            source="meta",
        ))
    return jobs


FETCHERS = {
    "amazon": fetch_amazon,
    "google": fetch_google,
    "meta": fetch_meta,
}


def fetch(config: dict) -> list[Job]:
    enabled = config.get("hyperscalers", {})
    jobs: list[Job] = []
    if enabled.get("microsoft"):
        try:
            # "microsoft_terms": the searches that found good roles in the
            # pilot; each search past page 1 or the fifth drew refusals.
            jobs.extend(fetch_microsoft(config.get("microsoft_terms") or config["search_terms"], config))
        except Exception as e:  # noqa: BLE001 - per-source isolation by design
            log.warning("SOURCE FAILURE microsoft: %s", e)
            health.record("microsoft", ok=False, error=e)
    for name, fetcher in FETCHERS.items():
        if not enabled.get(name):
            continue
        for term in config["search_terms"]:
            try:
                got = fetcher(term)
                jobs.extend(got)
                log.info("%s / %r: %d results", name, term, len(got))
                health.record(name, ok=True, count=len(got))
            except Exception as e:  # noqa: BLE001 - per-source isolation by design
                log.warning("SOURCE FAILURE %s / %r: %s", name, term, e)
                health.record(name, ok=False, error=e)
            time.sleep(1)
    return jobs
