"""Per-run archive: every unique posting fetched, what the run decided for
it, and its description.

State keeps only what passed the gates, and no descriptions, so a miss
could not be traced: a role first stored after the owner applied may have
been fetched and keyword-rejected, dropped by the screen, or never fetched,
and nothing said which (eval/applications.json, "Insufficient historical
evidence"). The archive answers that for 90 days. It is written to
ARCHIVE, kept out of git (.gitignore), and the workflow uploads it as an
artifact with 90-day retention.

Each row keeps two things apart. `path` is how the posting went through the
gates this run:
- passed_screen: passed the keyword filter, and the title screen kept it
- unjudged: passed the keyword filter; the screen was full or unavailable,
  or did not ask (its id is already on record for another opening)
- shielded: passed the keyword filter, exempt from the screen (a target
  employer, a protected title, a protected description)
- promoted: a keyword reject sent to the scorer by such an exemption
- rescued: a keyword reject the screen kept
- rescue_unjudged: a keyword reject sent to the screen, which gave no verdict
- restored: a stale remembered drop, judged again and reversed
- tier1_shielded, tier1_promoted, tier1_rescued: the same, and never sent
  that way without Tier 1 screening (screen.apply)
- screen_drop, dropped_again (a stale drop judged again and upheld),
  remembered_drop, deferred (over the run's cap), passed_over (no signal
  worth asking about), keyword_reject, excluded (a title exclusion), hidden
- tracked: already on record, not screened

`tier1` is true for a posting at a Tier 1 employer while Tier 1 screening is
on. The screen judges those leniently, so a rescued, restored or
passed_screen row with it may owe its verdict to Tier 1 too.

`outcome` is where it ended: new (stored this run), tracked (refreshed or
merged into an existing record) or turned_away (which, after a passing
path, means an owner hide rule). `record` is
its key in state/seen_jobs.json; `band` and `score` are that record's after
scoring, null when it has none.
"""
import gzip
import json
import logging
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import filters
from .models import Job

log = logging.getLogger(__name__)

ARCHIVE = Path("archive/run_archive.jsonl.gz")
DESCRIPTION_CAP = 6000


def path_of(j: Job, gate_id: str, paths: dict[str, str], config: dict) -> str:
    if gate_id in paths:
        return paths[gate_id]
    return "excluded" if filters.is_excluded(j, config["title_exclusions"]) else "keyword_reject"


def rows(raw: list[Job], paths: dict[str, str], keyword_ids: set[str],
         kept_ids: set[str], new_ids: set[str], config: dict, run: str,
         gate_ids: dict[int, str] | None = None,
         merged: dict[str, str] | None = None,
         tier1_ids: set[str] = frozenset()) -> list[dict]:
    """`paths` and `keyword_ids` go by the id a posting had at the gates,
    `kept_ids` and `new_ids` by its id now: split_new re-keys a second
    opening with a stored title. `gate_ids` maps id(job) to the former,
    `merged` a job id to the record it was merged into."""
    out = []
    # Several sources can return one posting, and not all send its text.
    text: dict[str, str] = {}
    for j in raw:
        if len(j.description or "") > len(text.get(j.job_id, "")):
            text[j.job_id] = j.description
    for j in {j.job_id: j for j in raw}.values():
        description = text.get(j.job_id, "")
        gate_id = (gate_ids or {}).get(id(j), j.job_id)
        out.append({
            "run": run, "job_id": j.job_id, "title": j.title, "company": j.company,
            "location": j.location, "source": j.source, "url": j.url,
            "apply_url": j.apply_url, "date_posted": j.date_posted,
            "keyword": "pass" if gate_id in keyword_ids else "reject",
            "path": path_of(j, gate_id, paths, config),
            "tier1": gate_id in tier1_ids,
            "outcome": ("new" if j.job_id in new_ids else
                        "tracked" if j.job_id in kept_ids else "turned_away"),
            "record": (j.job_id if j.job_id in new_ids else
                       (merged or {}).get(j.job_id) if j.job_id in kept_ids else None),
            "band": None, "score": None,
            "description_len": len(description),
            "description": description[:DESCRIPTION_CAP],
        })
    return out


def _save(out: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", errors="replace") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(path)


def write(raw: list[Job], paths: dict[str, str], keyword_ids: set[str],
          kept_ids: set[str], new_ids: set[str], config: dict,
          gate_ids: dict[int, str] | None = None,
          merged: dict[str, str] | None = None,
          tier1_ids: set[str] = frozenset(), path: Path = ARCHIVE) -> dict[str, dict[str, int]]:
    """Write the archive; returns the counts per path and per outcome. Never
    fails the run: the archive is evidence, not a product. Written before
    scoring, so a run that dies there still leaves it."""
    run = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    try:
        out = rows(raw, paths, keyword_ids, kept_ids, new_ids, config, run, gate_ids, merged, tier1_ids)
        counts = {k: dict(Counter(r[k] for r in out).most_common()) for k in ("path", "outcome")}
        _save(out, path)
        log.info("Run archive: %d postings (%s; %s) to %s", len(out),
                 *(", ".join(f"{k} {v}" for k, v in c.items()) for c in counts.values()), path)
    except Exception as e:  # noqa: BLE001
        log.warning("Run archive not written: %s", e)
        return {}
    return counts


def add_bands(seen: dict, path: Path = ARCHIVE) -> None:
    """Fill in each stored posting's band and score, once scored."""
    try:
        out = read(path)
        for r in out:
            rec = seen.get(r["record"])
            if rec:
                r["band"], r["score"] = rec.get("band"), rec.get("score")
        _save(out, path)
    except Exception as e:  # noqa: BLE001
        log.warning("Run archive: bands not added: %s", e)


def read(path: Path = ARCHIVE) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def rows_or_empty(path: Path = ARCHIVE) -> list[dict]:
    """This run's rows, or [] when the archive could not be written."""
    try:
        return read(path)
    except Exception as e:  # noqa: BLE001 — a cut-off gzip raises EOFError or zlib.error
        log.warning("Run archive not readable: %s", e)
        return []
