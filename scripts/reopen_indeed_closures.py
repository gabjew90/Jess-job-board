"""One-off: reopen records closed on an expired Indeed copy while the
employer's own Workday posting was still listed (Flex's Axiom roles,
2026-12-17). The sweep no longer closes those; this undoes the closures it
made before. Run from the repo root after pulling the latest state; commit
state/seen_jobs.json afterwards.

    git show <commit before the closing run>:state/seen_jobs.json > before.json
    python -m scripts.reopen_indeed_closures --closed 2026-12-17 --before before.json [--dry-run]

Records carry no reason for a closure, so the state from before the run
that closed them says which were Indeed copies then. A record reopens when
it was an open Indeed copy there, closed on the given day, went away by itself (not
the owner's verdict or a low score), no open record shares its ids, and the
latest Workday cache lists its posting without finding it, or the record's
own Workday page, gone. It takes the
listing's link, as split_new would have.
"""
import argparse
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from src import state as state_mod
from src.models import Job
from src.sources import workday
from src.util import Opening

log = logging.getLogger("reopen")


def main(closed_on: str, before: Path, dry_run: bool) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    loaded = workday._load_cache(json.loads(Path("config.json").read_text(encoding="utf-8")))
    if loaded is None:
        raise SystemExit("no usable Workday cache; nothing to judge by")
    data, jobs = loaded
    alive = data.get("alive", {})
    listed: dict[tuple, Job] = {}
    for job in jobs:
        if alive.get(job.url) is not False:
            for key in Opening.of(job).keys:
                listed.setdefault(key, job)
    was_indeed = {jid for jid, r in json.loads(before.read_text(encoding="utf-8")).items()
                  if r.get("active", True) and r.get("source") == "indeed"}
    seen = state_mod.load()
    held = {k for r in seen.values() if r.get("active", True) for k in Opening.of(r).keys}
    now = datetime.now(timezone.utc)
    reopened = 0
    for jid, rec in seen.items():
        if (jid not in was_indeed or not state_mod._market_closed(rec)
                or str(rec.get("closed", ""))[:10] != closed_on):
            continue
        own = rec.get("apply_url", "") if rec.get("apply_url_own") else ""
        if own and alive.get(own) is False:
            continue
        keys = Opening.of(rec).keys
        job = next((listed[k] for k in keys if k in listed), None)
        if job is None or not held.isdisjoint(keys):
            continue
        log.info("reopen [%s] %s @ %s -> %s", rec.get("band"), rec.get("title"), rec.get("company"), job.url)
        rec["active"] = True
        rec.pop("closed", None)
        rec.pop("relinked", None)
        rec.update(url=job.url, source=job.source, reopened=now.strftime("%Y-%m-%d"),
                   reopened_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        held.update(keys)
        reopened += 1
    log.info("%d reopened", reopened)
    if not dry_run and reopened:
        state_mod.save(seen)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--closed", required=True, help="closure day, YYYY-MM-DD")
    ap.add_argument("--before", required=True, type=Path,
                    help="state/seen_jobs.json from before the run that closed them")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    main(a.closed, a.before, a.dry_run)
