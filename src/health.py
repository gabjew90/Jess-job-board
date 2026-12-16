"""Per-run source health log, committed to state/source_health.json.

Every fetcher records each attempt here. Two failure modes matter for
maintenance: loud (exception → status ✗) and silent (fetch "succeeds" with
zero results, e.g. a WAF serving an empty page → status ⚠). The summary
tracks the last date each source actually produced results, so a fetcher
that quietly died weeks ago is visible on the dashboard and in the digest.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

FILE = Path("state/source_health.json")
MAX_RUNS = 120  # ~4 months of daily history

_current: dict[str, dict] = {}


def record(source: str, ok: bool, count: int = 0, error: str | None = None,
           tried: int = 1, failed: int | None = None) -> None:
    """One attempt, or `tried` of them at once, `failed` of which failed.
    "ok" means some attempt worked; summary() calls a source that also had
    failures "partial" (Microsoft refused some searches in 21 of 30 runs to
    2026-12-15 and showed as healthy every time)."""
    entry = _current.setdefault(source, {"ok": False, "count": 0, "error": None,
                                         "tried": 0, "failed": 0})
    entry["ok"] = entry["ok"] or ok
    entry["count"] += count
    entry["tried"] += tried
    entry["failed"] += (0 if ok else tried) if failed is None else failed
    if error and entry["error"] is None:
        entry["error"] = str(error)[:200]


def _load_runs() -> list[dict]:
    if FILE.exists():
        return json.loads(FILE.read_text()).get("runs", [])
    return []


def save_run() -> None:
    runs = _load_runs()
    runs.append({
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        # The attempt counts only where something failed: the file is
        # committed every run and most entries would say "1 of 1".
        "sources": {k: e if e.get("failed") else
                    {x: v for x, v in e.items() if x not in ("tried", "failed")}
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

    Statuses: ok, empty (answered, no results), partial (results, but some
    attempts failed), failed (every attempt did). A source with no results
    is never "partial": a block often shows as empty answers and one error.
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
                       else "ok" if total else "empty"),
            "count": total,
            "error": (f"{len(failed)} companies errored: "
                      f"{', '.join(k.split(':', 1)[1] for k in failed[:5])}"
                      if failed else None),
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
                  else "partial" if part else "ok")
        out.append({
            "source": source,
            "status": status,
            "count": entry["count"],
            "error": (f"{part} of {entry['tried']} searches failed: {entry.get('error')}"
                      if part else entry.get("error")),
            "last_results": last_results,
        })
    return out
