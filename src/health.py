"""Per-run source health log, committed to state/source_health.json.

Every fetcher records each attempt here. Two failure modes matter for
maintenance: loud (exception → status ✗) and silent (fetch "succeeds" with
zero results, e.g. a WAF serving an empty page → status ⚠). The summary
tracks the last date each source actually produced results, so a fetcher
that quietly died weeks ago is visible on the dashboard and in the digest.
"""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

FILE = Path("state/source_health.json")
MAX_RUNS = 120  # ~4 months of daily history

_current: dict[str, dict] = {}


# Of the searches a source answered: how many; how many left results unread;
# for those, the results read and the results the site has; and how many of
# them the site gave no total for (those add to neither sum).
COVERAGE = ("searches", "cut", "read", "total", "no_total")


def _entry(source: str) -> dict:
    return _current.setdefault(source, {"ok": False, "count": 0, "error": None,
                                        "tried": 0, "failed": 0})


def searched(source: str, term: str, read: int, total: int | None,
             limit: int | None = None) -> None:
    """One answered search: `read` results taken of the `total` the site says
    it has. A site that gives no total was probably cut when it returned
    `limit`, the most one search can. Fetchers call this besides record():
    an answer is not the same as having seen everything."""
    entry = _entry(source)
    for k in COVERAGE:
        entry.setdefault(k, 0)
    entry["searches"] += 1
    known = isinstance(total, int) and total >= read   # fewer than it returned: not a total
    if read < total if known else limit is not None and read >= limit:
        entry["cut"] += 1
        if known:
            entry["read"] += read
            entry["total"] += total
        else:
            entry["no_total"] += 1
        log.info("UNREAD %s / %r: read %d of %s", source, term, read, total if known else "more")


# A cut source whose postings mostly passed the relevance filter likely has
# more on-topic roles past what it read (NVIDIA on 2026-12-17: 7 of 8
# Workday searches cut, 140 of 686 read, 35% of what was read on-topic).
MISSING_SHARE = 0.3


def relevant(counts: dict[str, int]) -> None:
    """How many of each source's postings passed the relevance filter this
    run, keyed by source-health label."""
    for source, n in counts.items():
        if source in _current:
            _current[source]["relevant"] = n


def missing(entry: dict) -> str:
    """'35% of 105 on-topic; read 140 of 686' for a cut source whose read
    postings were mostly on-topic, or ""."""
    count, rel = entry.get("count", 0), entry.get("relevant")
    if not entry.get("cut") or rel is None or not count or rel / count < MISSING_SHARE:
        return ""
    read, total = entry.get("read", 0), entry.get("total", 0)
    return (f"{rel / count:.0%} of {count} on-topic"
            + (f"; read {read:,} of {total:,}" if total else ""))


def _unread(entries: list[dict]) -> str:
    """'5 of 7 searches left results unread (read 100 of 2,310)', or ""."""
    _, cut, read, total, no_total = (sum(e.get(k, 0) for e in entries) for k in COVERAGE)
    if not cut:
        return ""
    # An entry saved without its counts had nothing cut: one search (a
    # watched company), if it answered.
    searches = sum(e.get("searches", 1 if e["ok"] else 0) for e in entries)
    parts = ([f"read {read:,} of {total:,}"] if cut > no_total else []) + (
        [f"{no_total} returned the most one search can"] if no_total else [])
    return f"{cut} of {searches} searches left results unread ({'; '.join(parts)})"


def record(source: str, ok: bool, count: int = 0, error: str | None = None,
           tried: int = 1, failed: int | None = None, coverage: dict | None = None) -> None:
    """One attempt, or `tried` of them at once, `failed` of which failed.
    "ok" means some attempt worked; summary() calls a source that also had
    failures "partial" (Microsoft refused some searches in 21 of 30 runs to
    2026-12-15 and showed as healthy every time). `coverage` adds searched()
    figures collected elsewhere (the Workday cache)."""
    entry = _entry(source)
    for k, v in (coverage or {}).items():
        entry[k] = entry.get(k, 0) + v
    entry["ok"] = entry["ok"] or ok
    entry["count"] += count
    entry["tried"] += tried
    entry["failed"] += (0 if ok else tried) if failed is None else failed
    if error and entry["error"] is None:
        entry["error"] = str(error)[:200]


def finished(source: str, count: int) -> None:
    """A fetch that produced results, however many searches it took: those
    searched() saw answered, and the failed ones are recorded already."""
    entry = _entry(source)
    answered = entry.get("searches", 0) - (entry["tried"] - entry["failed"])
    record(source, ok=True, count=count, tried=answered or (0 if entry["failed"] else 1))


def _load_runs() -> list[dict]:
    if FILE.exists():
        return json.loads(FILE.read_text()).get("runs", [])
    return []


def save_run() -> None:
    runs = _load_runs()
    runs.append({
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        # The attempt counts only where something failed, and the coverage
        # only where something was left unread: the file is committed every
        # run and most entries would say "1 of 1".
        "sources": {k: {x: v for x, v in e.items()
                        if (e.get("failed") or x not in ("tried", "failed"))
                        and (e.get("cut") or x not in (*COVERAGE, "relevant"))}
                    for k, e in _current.items()},
    })
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps({"runs": runs[-MAX_RUNS:]}, indent=1) + "\n")


WATCH_PREFIX = "indeed-watch:"


def summary() -> list[dict]:
    """Latest status per source, plus the last date it produced results.

    Company-watch entries are rolled up: most watched employers legitimately
    have no matching openings on a given day, so per-company "empty" would
    drown the digest. The roster reports failed or empty only when EVERY
    watched company did — the signature of a block, not of a quiet hiring
    week — and partial when some errored. Per-company detail stays in the
    raw history file.

    Statuses: ok, empty (answered, no results), truncated (every search
    answered, some with more results than were read), partial (results, but
    some attempts failed), failed (every attempt did). A source with no
    results is never "partial": a block often shows as empty answers and one
    error. "unread" says what was left, whatever the status.
    """
    runs = _load_runs()
    if not runs:
        return []
    latest = runs[-1]
    out = []
    watch = {k: v for k, v in latest["sources"].items() if k.startswith(WATCH_PREFIX)}
    if watch:
        total = sum(e["count"] for e in watch.values())
        failed = [k for k, e in watch.items() if not e["ok"]]
        producing = sum(1 for e in watch.values() if e["count"] > 0)
        last_results = next(
            (r["date"][:10] for r in reversed(runs)
             if any(k.startswith(WATCH_PREFIX) and e["count"] > 0
                    for k, e in r["sources"].items())),
            None,
        )
        out.append({
            "source": f"indeed-watch ({producing}/{len(watch)} producing)",
            # An exception is never routine — surface it even when other
            # companies produced. Emptiness is only alarming roster-wide.
            "status": ("failed" if failed and not total else "partial" if failed
                       else "empty" if not total
                       else "truncated" if _unread(list(watch.values())) else "ok"),
            "count": total,
            "error": (f"{len(failed)} companies errored: "
                      f"{', '.join(k.split(':', 1)[1] for k in failed[:5])}"
                      if failed else None),
            "unread": _unread(list(watch.values())),
            "last_results": last_results,
        })
    for source, entry in sorted(latest["sources"].items()):
        if source.startswith(WATCH_PREFIX):
            continue
        last_results = next(
            (r["date"][:10] for r in reversed(runs)
             if r["sources"].get(source, {}).get("count", 0) > 0),
            None,
        )
        part = entry["ok"] and entry.get("failed", 0)
        status = ("failed" if not entry["ok"] else "empty" if not entry["count"]
                  else "partial" if part else "truncated" if _unread([entry]) else "ok")
        out.append({
            "source": source,
            "status": status,
            "count": entry["count"],
            "error": (f"{part} of {entry['tried']} searches failed: {entry.get('error')}"
                      if part else entry.get("error")),
            "unread": _unread([entry]),
            "missing": missing(entry),
            "last_results": last_results,
        })
    return out
