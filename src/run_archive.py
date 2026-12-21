"""Per-run archive: every unique posting fetched, what the run decided for
it, and its description.

State keeps only what passed the gates, and no descriptions, so a miss
could not be traced: a role first stored after the owner applied may have
been fetched and keyword-rejected, dropped by the screen, or never fetched,
and nothing said which (eval/applications.json, "Insufficient historical
evidence"). The archive answers that for 90 days. It is written to
ARCHIVE, kept out of git (.gitignore), and the workflow uploads it as an
artifact with 90-day retention.

Decisions:
- new: stored this run and sent to the scorer
- tracked: an existing record, refreshed
- keyword_reject: rejected by the keyword filter, nothing else applied
- excluded: a title exclusion
- remembered_drop, screen_drop, rescued, restored, promoted,
  tier1_promoted, passed_over, deferred, hidden: see screen.apply
- other: passed the gates but not kept (an owner hide rule)
"""
import gzip
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from . import filters
from .models import Job

log = logging.getLogger(__name__)

ARCHIVE = Path("archive/run_archive.jsonl.gz")
DESCRIPTION_CAP = 6000


def decide(j: Job, decisions: dict[str, str], keyword_ids: set[str], kept_ids: set[str],
           new_ids: set[str], config: dict) -> str:
    if j.job_id in new_ids:
        return "new"
    if j.job_id in decisions:
        return decisions[j.job_id]
    if filters.is_excluded(j, config["title_exclusions"]):
        return "excluded"
    if j.job_id in kept_ids:
        return "tracked"
    if j.job_id not in keyword_ids:
        return "keyword_reject"
    return "other"


def rows(raw: list[Job], decisions: dict[str, str], keyword_ids: set[str],
         kept_ids: set[str], new_ids: set[str], config: dict, run: str) -> list[dict]:
    out = []
    for j in {j.job_id: j for j in raw}.values():
        out.append({
            "run": run, "job_id": j.job_id, "title": j.title, "company": j.company,
            "location": j.location, "source": j.source, "url": j.url,
            "apply_url": j.apply_url, "date_posted": j.date_posted,
            "keyword": "pass" if j.job_id in keyword_ids else "reject",
            "decision": decide(j, decisions, keyword_ids, kept_ids, new_ids, config),
            "description_len": len(j.description or ""),
            "description": (j.description or "")[:DESCRIPTION_CAP],
        })
    return out


def write(raw: list[Job], decisions: dict[str, str], keyword_ids: set[str],
          kept_ids: set[str], new_ids: set[str], config: dict,
          path: Path = ARCHIVE) -> dict[str, int]:
    """Write the archive; returns the count per decision. Never fails the
    run: the archive is evidence, not a product."""
    run = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    counts: dict[str, int] = {}
    try:
        out = rows(raw, decisions, keyword_ids, kept_ids, new_ids, config, run)
        for r in out:
            counts[r["decision"]] = counts.get(r["decision"], 0) + 1
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as f:
            for r in out:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        log.info("Run archive: %d postings (%s) to %s", len(out),
                 ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])),
                 path)
    except Exception as e:  # noqa: BLE001
        log.warning("Run archive not written: %s", e)
        return {}
    return counts


def read(path: Path = ARCHIVE) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f]
