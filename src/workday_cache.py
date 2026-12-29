"""Fetch Workday from a network it answers, for the GitHub runs to read.

Workday answers cloud networks, GitHub's runners included, with a bot
challenge, so the daily run cannot ask it directly (see
sources/workday.py). This runs on the owner's own computer, once a day,
for each repo named: the board searches from that repo's config, a
liveness verdict for every Workday posting its state still lists as open,
and the description of each posting the daily run may score as new.
Each repo's result is <repo name>.json, which that repo's config
"workday_cache_url" points at once it is published.

    python -m src.workday_cache --repo owner/name [--repo ...] --publish
    python -m src.workday_cache --repo owner/name --out DIR      (no push)

--publish commits the files to the `workday-cache` branch of the clone it
runs in and pushes it. It works in a temporary worktree, so the clone's
own checkout is left as it was.
"""
import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path

import requests

from . import descriptions, expiry, filters, health, screen
from .models import Job
from .sources import workday
from .state import Tracked, has_range
from .util import (HEADERS, company_key, extract_pay, group_key, not_salary, pay_max_yearly,
                   posting_key)

log = logging.getLogger(__name__)

RAW = "https://raw.githubusercontent.com/{repo}/main/{path}"
RAW_WAITS = (15, 60, 180, 300)   # seconds before each repeat of a failed GitHub read
PROBE_GAP = 4   # seconds between two single-posting requests to one tenant
# Descriptions asked for per repo and night. A usual day adds 10 to 30 new
# Workday postings, a newly added board up to 184 (2026-09-03). The next
# daily run scores what is left over without one, so target employers are
# asked first.
DESCRIPTIONS_PER_RUN = 250
DESCRIPTION_CHARS = 10000   # kept per posting; the scorer reads an excerpt


def _raw(repo: str, path: str):
    """A JSON file from the repo's main. A passing failure (a 5xx or 429
    from GitHub's file host, a dropped connection) is asked again after
    each of RAW_WAITS: this runs once a night, so giving up costs the repo
    a day of Workday postings. Any other refusal, a 404 above all, is final."""
    url = RAW.format(repo=repo, path=path)
    for wait in (*RAW_WAITS, None):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=60)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as e:   # a body cut off midway included
            status = e.response.status_code if e.response is not None else None
            if wait is None or (status is not None and status < 500 and status != 429):
                raise
            log.warning("%s %s: %s; asking again in %ds", repo, path, e, wait)
            time.sleep(wait)


def probe_urls(seen: dict) -> list[str]:
    """The URLs the expiry sweep will ask about: each open Workday record,
    and each open Indeed record's own Workday apply link."""
    urls: dict[str, None] = {}
    for rec in seen.values():
        if not rec.get("active", True):
            continue
        if rec.get("source") == "workday":
            urls[rec.get("url", "")] = None
        elif rec.get("source") == "indeed":
            target = expiry._apply_target(rec)
            if target and target[0] == "workday":
                urls[target[1]] = None
    return [u for u in urls if expiry.WORKDAY_URL.match(u)]


def _paced(urls: list[str], skip=lambda url: False, next_ok: dict[str, float] | None = None):
    """The URLs one tenant at a time in turn, so no tenant sees a burst:
    PROBE_GAP seconds pass between the end of one request to a tenant and
    the start of its next. A URL `skip` is true for when its turn comes is
    passed over without waiting. `next_ok` carries the pacing from one call
    to the next."""
    by_host: dict[str, list[str]] = {}
    for url in urls:
        by_host.setdefault(url.split("/")[2], []).append(url)
    next_ok = {} if next_ok is None else next_ok
    for n in range(max((len(v) for v in by_host.values()), default=0)):
        for host, host_urls in by_host.items():
            if n >= len(host_urls) or skip(host_urls[n]):
                continue
            wait = next_ok.get(host, 0) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            yield host_urls[n]
            next_ok[host] = time.monotonic() + PROBE_GAP


def probe(urls: list[str]) -> dict[str, bool]:
    """{url: alive} for the URLs that got a definite answer."""
    out: dict[str, bool] = {}
    for url in _paced(urls):
        verdict = expiry._workday_alive(url)
        if verdict is not None:
            out[url] = verdict
    return out


def unscored(jobs: list[Job], config: dict, seen: dict, screened: dict) -> list[list[Job]]:
    """The postings the daily run may score as new: those the keyword
    filter passes on title, then those the title screen could rescue, each
    with target employers first, as four lists. Left out: postings already tracked under any of the identities
    state.split_new matches on, and remembered title-screen drops, except a
    keyword pass at a target employer, which no drop holds back."""
    # An open record without a score, or flagged for another, is scored by
    # the daily run (state.unscored_active, rescore_due), which needs the
    # description for that.
    tracked = {k: r for k, r in seen.items()
               if not r.get("active", True) or ("score" in r and not r.get("rescore"))}
    records = Tracked(tracked)
    targets = screen._targets(config)

    monitored = screen._monitored(config)

    def is_new(j: Job) -> bool:
        if (j.job_id in screened and company_key(j.company) not in targets
                and not screen.protected(j, config, monitored)):
            return False
        # The match split_new makes; one the owner closed does not absorb
        # a relisting.
        match = records.find(j)
        return match is None or (bool(match.get("owner_closed")) and match is not tracked.get(j.job_id))

    # One copy of an opening listed in several places: split_new scores the first.
    first: dict[tuple, Job] = {}
    fresh = [j for j in jobs if is_new(j)]
    kept = filters.apply_filters(fresh, config)
    kept_ids = {j.job_id for j in kept}
    rescuable = [j for j in fresh if j.job_id not in kept_ids
                 and (j.job_id not in screened or screen.protected(j, config, monitored))
                 and filters.rescue_signal(j.title, config)
                 and not filters.is_excluded(j, config["title_exclusions"])]
    for j in kept + rescuable:
        first.setdefault((group_key(j.company, j.title), posting_key(j.url)), j)
    groups_out: list[list[Job]] = [[], [], [], []]
    for j in first.values():
        groups_out[2 * (j.job_id not in kept_ids)
                   + (company_key(j.company) not in targets)].append(j)
    return groups_out


def salary_range(text: str) -> str:
    """The posted salary range in a description, or "". Pay stored here
    keeps the scorer from filling it in and feeds the pay floor, so doubt
    returns "": a single figure (often the bottom of a range), a bonus or a
    budget ("$5-10 million" comes out of extract_pay as "$5-10"), or an
    amount no salary has."""
    pay = extract_pay(text)
    if not has_range(pay) or not 30_000 <= (pay_max_yearly(pay) or 0) <= 1_000_000:
        return ""
    at = text.find(pay)   # -1 when extract_pay rebuilt it, having checked the context
    if at >= 0 and (not_salary(text, at)
                    or re.match(r"\s?(?:million|billion|[MB]\b)", text[at + len(pay):], re.I)
                    or re.search(r"million|billion", pay, re.I)):
        return ""
    return pay


def _published_descriptions(config: dict) -> dict[str, tuple[str, str]]:
    """{url: (description, pay)} from the last published cache, so a posting
    still waiting to be scored is not asked for again. Empty when
    unreadable."""
    try:
        resp = requests.get(config["workday_cache_url"], headers=HEADERS, timeout=60)
        resp.raise_for_status()
        return {j["url"]: (j["description"], j.get("pay") or "")
                for j in resp.json()["jobs"] if j.get("description")}
    except Exception as e:  # noqa: BLE001 - only costs a repeat request
        log.info("last published descriptions not read: %s", e)
        return {}


def add_descriptions(groups: list[list[Job]], known: dict[str, tuple[str, str]]) -> None:
    """Fill in description and pay in place, from `known` or else from
    Workday, at most DESCRIPTIONS_PER_RUN requests, each group before the
    next. A tenant that refused
    (429 after the shared retries) is not asked again tonight, and takes no
    slot. Work mode is left to the scorer: state.split_new treats one set
    here as the source's own and would blank it the next day, when the
    tracked posting comes without its description."""
    refused = lambda url: url.split("/")[2] in workday._gave_up  # noqa: E731
    by_url = {j.url: j for group in groups for j in group}
    found = {u: known[u] for u in by_url if u in known}
    reused, asked = len(found), 0
    next_ok: dict[str, float] = {}
    for url in chain.from_iterable(
            _paced([j.url for j in group if j.url not in known and expiry.WORKDAY_URL.match(j.url)],
                   refused, next_ok) for group in groups):
        if asked >= DESCRIPTIONS_PER_RUN:
            break
        asked += 1
        if text := descriptions._workday(url):
            # Pay first: it often stands at the very end.
            found[url] = (text[:DESCRIPTION_CHARS], salary_range(text))
    for url, (text, pay) in found.items():
        job = by_url[url]
        job.description, job.pay = text, job.pay or pay
    log.info("descriptions: %d postings wanted; %d reused, %d of %d requests answered, "
             "%d left without one", len(by_url), reused, len(found) - reused, asked,
             len(by_url) - len(found))


def build(repo: str) -> dict:
    config = _raw(repo, "config.json")
    seen = _raw(repo, "state/seen_jobs.json")
    health._current.clear()
    workday._slept = 0.0          # each repo gets its own retry allowance
    workday._gave_up.clear()
    jobs = workday.fetch_direct(config)
    boards = {k: dict(v) for k, v in health._current.items() if k.startswith("workday:")}
    answered = sum(1 for b in boards.values() if b["ok"])
    if answered * 2 < len(boards):
        # Refused here too: keep the last good cache, which the daily run
        # trusts for CACHE_MAX_AGE_HOURS, instead of replacing it with this.
        raise RuntimeError(f"only {answered} of {len(boards)} boards answered; nothing written")
    urls = probe_urls(seen)
    alive = probe(urls)
    log.info("%s: %d postings from %d of %d boards; %d of %d liveness answers (%d gone)",
             repo, len(jobs), answered, len(boards),
             len(alive), len(urls), sum(1 for v in alive.values() if not v))
    try:
        try:
            screened = _raw(repo, "state/screened_out.json")
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 404:
                raise
            screened = {}   # a new board has none yet
        add_descriptions(unscored(jobs, config, seen, screened), _published_descriptions(config))
    except Exception as e:  # noqa: BLE001 - the postings are worth publishing without them
        log.warning("%s: descriptions not fetched: %s", repo, e)
    return {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "boards": boards, "jobs": [j.to_dict() for j in jobs], "alive": alive}


BRANCH = "workday-cache"
GIT_TIMEOUT = 300   # seconds for any one git command


def _git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    # Unattended: a credential or passphrase prompt must fail, not wait.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True,
                          timeout=GIT_TIMEOUT, env=env, stdin=subprocess.DEVNULL)


def publish(files: list[Path]) -> None:
    """Commit `files` under workday_cache/ on origin's BRANCH and push."""
    tmp = Path(tempfile.mkdtemp())
    pub = tmp / "pub"
    try:
        # Exit 2 means the branch is not there yet; any other failure is one.
        exists = _git("ls-remote", "--exit-code", "--heads", "origin", BRANCH, check=False)
        if exists.returncode == 0:
            _git("fetch", "-q", "origin", BRANCH)
            _git("worktree", "add", "-q", "--detach", str(pub), "FETCH_HEAD")
        elif exists.returncode == 2:   # first publish: a branch holding nothing but the cache
            _git("worktree", "add", "-q", "--detach", str(pub), "HEAD")
            _git("checkout", "-q", "--orphan", f"{BRANCH}-init", cwd=pub)
            _git("rm", "-rqf", ".", cwd=pub)
        else:
            raise subprocess.CalledProcessError(exists.returncode, exists.args, stderr=exists.stderr)
        (pub / "workday_cache").mkdir(exist_ok=True)
        for f in files:
            shutil.copy(f, pub / "workday_cache" / f.name)
        _git("add", "-f", "workday_cache", cwd=pub)
        _git("commit", "-qm", f"workday cache {datetime.now(timezone.utc):%Y-%m-%d}", cwd=pub)
        _git("push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=pub)
    finally:
        _git("worktree", "remove", "--force", str(pub), check=False)
        _git("branch", "-qD", f"{BRANCH}-init", check=False)
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", action="append", required=True)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--out")
    where.add_argument("--publish", action="store_true")
    args = ap.parse_args()
    out = Path(args.out or tempfile.mkdtemp())
    out.mkdir(parents=True, exist_ok=True)
    written, failed = [], 0
    for repo in args.repo:
        try:
            data = build(repo)
        except Exception as e:  # noqa: BLE001 - one repo must not stop the other
            log.error("%s: %s", repo, e)
            failed += 1
            continue
        path = out / f"{repo.split('/')[-1]}.json"
        path.write_text(json.dumps(data, sort_keys=True, indent=0) + "\n", encoding="utf-8")
        written.append(path)
    if args.publish and written:
        try:
            publish(written)
            log.info("published %s", ", ".join(p.name for p in written))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            log.error("publish failed: git %s: %s", " ".join(e.cmd[1:4]),
                      (e.stderr or "timed out or refused").strip())
            failed += 1
        finally:
            shutil.rmtree(out, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
