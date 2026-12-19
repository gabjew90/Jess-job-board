"""jobspy source: Indeed, Glassdoor, ZipRecruiter, Google Jobs.

Each (site, term) pair is fetched independently so one blocked or broken
site never kills the run. Failures are logged loudly for the Actions log.
"""
import logging
import time

import pandas as pd
from jobspy import scrape_jobs

from .. import health
from ..models import Job
from ..util import extract_pay, infer_work_mode, workday_public_url

log = logging.getLogger(__name__)

DEFAULT_RESULTS = 50


def _s(value) -> str:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    return str(value)


def _pay(row) -> str:
    lo, hi = row.get("min_amount"), row.get("max_amount")
    if lo and hi and not pd.isna(lo) and not pd.isna(hi):
        unit = {"yearly": "yr", "hourly": "hr", "monthly": "mo"}.get(
            _s(row.get("interval")), _s(row.get("interval")))
        return f"${lo:,.0f}–${hi:,.0f}" + (f"/{unit}" if unit else "")
    return extract_pay(_s(row.get("description")))


def _mode(row) -> str:
    # Not jobspy's is_remote: it is True whenever "remote" appears anywhere
    # in the description ("remote diagnostics" made a Palo Alto Tesla role
    # read remote, 2026-10-23).
    return infer_work_mode(_s(row.get("title")), _s(row.get("location")),
                           _s(row.get("description")))


# Indeed's page size in jobspy: a frame of whole pages short of the depth
# asked may be a later page refused mid-burst, not the end of the results.
INDEED_PAGE = 100


def _maybe_cut(n: int, wanted: int) -> bool:
    return n >= wanted or (n > 0 and n % INDEED_PAGE == 0)


# The watch query's topics, asked one at a time when the joint search is full.
WATCH_TOPICS = ("energy", "power", '"data center"')


def fetch(config: dict) -> list[Job]:
    jobs: list[Job] = []
    boards = config.get("workday_boards", [])
    # Company watch: employers without direct boards (Meta, Tesla...) get
    # burial-proof targeted queries — topic searches take a ranked slice per
    # term and Indeed's ranking routinely buries watched companies' roles.
    depth = config.get("results_per_term", DEFAULT_RESULTS)
    # A big employer fills one search before its on-topic roles run out
    # (Tesla, Vertiv, Oracle, Eaton, Apple: exactly 50 each on 2026-12-18,
    # and Tesla's Powercore role was past them). With "indeed_watch_split"
    # on, a search that comes back full is asked again one topic at a time.
    split = config.get("indeed_watch_split", False)
    # The watch's own depth: 50 was this project's setting, not Indeed's
    # (jobspy pages on with Indeed's cursor), and 17 watch searches still
    # came back full at 50 on 2026-12-19.
    watch_depth = config.get("watch_results_per_term", depth)
    for company in config.get("indeed_company_watch", []):
        # Per-company health keys: jobspy returns an EMPTY FRAME (not an
        # exception) when Indeed blocks a request, so a shared key would
        # hide a mid-roster block behind the roster's total.
        label = f"indeed-watch:{company}"
        joint = f'company:"{company}" (energy OR power OR "data center")'
        queries = [joint]
        seen_urls: set[str] = set()
        topic_read = None   # set once the joint search is split
        try:
            while queries:
                query = queries.pop(0)
                if query is not joint:
                    time.sleep(1)   # Indeed answers a burst with empty frames
                df = scrape_jobs(site_name=["indeed"], search_term=query,
                                 location=config.get("location", "United States"),
                                 results_wanted=watch_depth,
                                 hours_old=config.get("watch_hours_old", 168),
                                 country_indeed="USA", verbose=0)
                for _, row in df.iterrows():
                    url = _s(row.get("job_url"))
                    if url and url in seen_urls:
                        continue
                    seen_urls.add(url)
                    jobs.append(Job(
                        title=_s(row.get("title")),
                        company=_s(row.get("company")),
                        location=_s(row.get("location")),
                        url=url,
                        source="indeed",
                        description=_s(row.get("description")),
                        date_posted=_s(row.get("date_posted")),
                        pay=_pay(row),
                        work_mode=_mode(row),
                        apply_url=workday_public_url(_s(row.get("job_url_direct")), boards),
                    ))
                log.info("jobspy company-watch %r: %d results", query, len(df))
                cut = _maybe_cut(len(df), watch_depth)
                if query is joint and split and cut:
                    queries += [f'company:"{company}" {t}' for t in WATCH_TOPICS]
                    topic_read = 0
                    continue
                if topic_read is not None:
                    topic_read += len(df)
                # Indeed gives no total; a possibly cut search counts as cut.
                health.searched(label, query, len(df), None, limit=len(df) if cut else watch_depth)
            if topic_read == 0:
                # Topics of a full search all came back empty: Indeed blocked
                # them, so the joint search stays the one answer, and was cut.
                health.searched(label, joint, len(seen_urls), None, limit=watch_depth)
            health.record(label, ok=True, count=len(seen_urls))
        except Exception as e:  # noqa: BLE001 - per-source isolation by design
            log.warning("SOURCE FAILURE company-watch %r: %s", company, e)
            if seen_urls:   # earlier searches' postings are kept: partial
                health.record(label, ok=True, count=len(seen_urls), error=e, tried=2, failed=1)
            else:
                health.record(label, ok=False, error=e)
        time.sleep(1)

    # "indeed_search_terms" are extra phrases for the Indeed search only.
    # "search_terms" is also sent to every Workday, SuccessFactors,
    # career-site and hyperscaler board, so a phrase added there costs one
    # request per board per run.
    extra = config.get("indeed_search_terms") or []
    if isinstance(extra, str):
        extra = [extra]
    shared = {t.strip().casefold() for t in config["search_terms"]}
    by_key: dict[str, str] = {}
    for t in [*config["search_terms"], *extra]:
        if t and t.strip():
            by_key.setdefault(t.strip().casefold(), t.strip())  # first spelling wins
    terms = list(by_key.values())
    for term in terms:
        indeed_only = term.casefold() not in shared
        for site in config["sites"]:
            if indeed_only and site != "indeed":
                continue
            # An extra phrase reports under its own key: jobspy returns an
            # empty frame when Indeed blocks a request, and the shared key
            # would hide a phrase that never returns anything.
            label = f"jobspy:{site}:{term}" if indeed_only else f"jobspy:{site}"
            try:
                df = scrape_jobs(
                    site_name=[site],
                    search_term=term,
                    # Google Jobs needs a natural-language query with locale
                    # and freshness to return results.
                    google_search_term=f"{term} jobs in the United States since last week",
                    location=config.get("location", "United States"),
                    results_wanted=depth,
                    hours_old=config.get("hours_old", 72),
                    country_indeed="USA",
                    verbose=0,
                )
                for _, row in df.iterrows():
                    jobs.append(Job(
                        title=_s(row.get("title")),
                        company=_s(row.get("company")),
                        location=_s(row.get("location")),
                        url=_s(row.get("job_url")),
                        source=_s(row.get("site")) or site,
                        description=_s(row.get("description")),
                        date_posted=_s(row.get("date_posted")),
                        pay=_pay(row),
                        work_mode=_mode(row),
                        apply_url=workday_public_url(_s(row.get("job_url_direct")), boards),
                    ))
                log.info("jobspy %s / %r: %d results", site, term, len(df))
                health.searched(label, term, len(df), None, limit=depth)
                health.record(label, ok=True, count=len(df))
            except Exception as e:  # noqa: BLE001 - per-source isolation by design
                log.warning("SOURCE FAILURE jobspy %s / %r: %s", site, term, e)
                health.record(label, ok=False, error=e)
            time.sleep(1)
    return jobs
