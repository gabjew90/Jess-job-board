"""Fetch Workday from a network it answers, for the GitHub runs to read.

Workday refuses GitHub's runners whatever the pacing, so the daily run
cannot ask it directly (see sources/workday.py). This runs elsewhere, once
a day, for each repo named: the board searches from that repo's config,
and a liveness verdict for every Workday posting its state still lists as
open. The result goes to <out>/<repo name>.json, which the repo's config
"workday_cache_url" points at once it is published.

    python -m src.workday_cache --repo owner/name [--repo ...] --out DIR
"""
import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from . import expiry, health
from .sources import workday
from .util import HEADERS

log = logging.getLogger(__name__)

RAW = "https://raw.githubusercontent.com/{repo}/main/{path}"
PROBE_GAP = 4   # seconds between two liveness probes of one tenant


def _raw(repo: str, path: str):
    resp = requests.get(RAW.format(repo=repo, path=path), headers=HEADERS, timeout=60)
    resp.raise_for_status()
    return resp.json()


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


def probe(urls: list[str]) -> dict[str, bool]:
    """{url: alive} for the URLs that got a definite answer, asked one
    tenant at a time in turn so no tenant sees a burst."""
    by_host: dict[str, list[str]] = {}
    for url in urls:
        by_host.setdefault(url.split("/")[2], []).append(url)
    out: dict[str, bool] = {}
    next_ok: dict[str, float] = {}
    for n in range(max((len(v) for v in by_host.values()), default=0)):
        for host, host_urls in by_host.items():
            if n >= len(host_urls):
                continue
            wait = next_ok.get(host, 0) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            verdict = expiry._workday_alive(host_urls[n])
            next_ok[host] = time.monotonic() + PROBE_GAP
            if verdict is not None:
                out[host_urls[n]] = verdict
    return out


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
    return {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "boards": boards, "jobs": [j.to_dict() for j in jobs], "alive": alive}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", action="append", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    failed = 0
    for repo in args.repo:
        try:
            data = build(repo)
        except Exception as e:  # noqa: BLE001 - one repo must not stop the other
            log.error("%s: %s", repo, e)
            failed += 1
            continue
        (out / f"{repo.split('/')[-1]}.json").write_text(json.dumps(data, sort_keys=True, indent=0) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
