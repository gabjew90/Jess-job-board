"""One line per live run in state/metrics.json, for the four-week
stabilization review (owner, 2026-12-21): runtime, model work, what each
screening path ended up rated, how long postings took to reach the board, and
which channels a Top or Strong posting came through. Facts only; nothing
here changes a run."""
import json
import logging
import math
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from .util import company_key

log = logging.getLogger(__name__)
FILE = Path("state/metrics.json")
KEEP = 200
CHANNEL_DAYS = 14
SECOND_LOOK = ("restored", "dropped_again", "rescued", "promoted")


def row(started: datetime, now: datetime, archive: list[dict], raw: list, merged: dict,
        new_ids: set, before: dict, seen: dict, screen_stats: dict, scored: int, health: list[dict],
        digest: bool, chunk: int = 40) -> dict:
    ratings: dict[str, Counter] = {}
    for r in archive:
        if r["outcome"] == "new" or r["path"] in SECOND_LOOK:
            # A copy merged into a record the board already had recovers nothing.
            result = (r["band"] or "unrated") if r["outcome"] == "new" else r["outcome"]
            ratings.setdefault(r["path"], Counter())[result] += 1
    channels: dict[str, set] = {}
    for j in raw:
        channels.setdefault(merged.get(j.job_id, j.job_id), set()).add(j.source)
    # A copy the gates turned away still shows its channel had the role.
    role = lambda company, title: (company_key(company or ""), " ".join((title or "").lower().split()))
    filtered: dict[tuple, set] = {}
    for r in archive:
        if r["outcome"] == "turned_away":
            filtered.setdefault(role(r["company"], r["title"]), set()).add(r["source"])
    for jid in channels:
        if rec := seen.get(jid):
            channels[jid] |= filtered.get(role(rec.get("company"), rec.get("title")), set())
    fits = []
    # Every record this run raised to Top or Strong, not only new ones: one
    # whose scoring failed is rated on a later run. `before`: {id: old band}.
    good = ("top", "strong")
    for jid in sorted(j for j, band in before.items() if band not in good):
        rec = seen.get(jid) or {}
        if rec.get("band") in good:
            fits.append({"record": jid, "band": rec["band"], "title": rec.get("title"),
                         "company": rec.get("company"), "posted": rec.get("date_posted") or None,
                         "found": rec.get("first_seen_at"), "new": jid in new_ids,
                         "channels": sorted(channels.get(jid, []))})
    # A second channel may bring the same posting days later.
    recent = (now - timedelta(days=CHANNEL_DAYS)).strftime("%Y-%m-%d")
    later = {jid: sorted(found) for jid, found in sorted(channels.items())
             if (rec := seen.get(jid)) and rec.get("band") in good
             and (rec.get("first_seen") or "") >= recent}
    return {
        "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "minutes": round((now - started).total_seconds() / 60, 1),
        "digest": digest, "new": len(new_ids), "scored": scored,
        "scoring_calls": math.ceil(scored / chunk),
        "screen": {k: screen_stats.get(k) for k in
                   ("screened", "rescued", "dropped", "held", "stale", "rejudged", "restored")},
        "ratings_by_path": {p: dict(c) for p, c in sorted(ratings.items())},
        "second_look": [{"record": r["record"], "path": r["path"], "band": r["band"],
                         "title": r["title"], "company": r["company"]}
                        for r in archive if r["path"] in ("restored", "rescued", "promoted") and r["outcome"] == "new"],
        "fits": fits,
        "channels_of_recent_fits": later,
        "failed_sources": sorted(s["source"] for s in health if s.get("status") == "failed"),
    }


def add(**kw) -> None:
    """Append this run's row. Never fails the run."""
    try:
        rows = json.loads(FILE.read_text()) if FILE.exists() else []
        rows.append(row(**kw))
        FILE.parent.mkdir(parents=True, exist_ok=True)
        FILE.write_text(json.dumps(rows[-KEEP:], indent=1) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("Run metrics not written: %s", e)
