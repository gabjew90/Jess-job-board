"""Application regression benchmark.

eval/applications.json holds every submitted application, classified once
by hand from evidence into one of ten causes (see its "about"). This module:

- replays today's deterministic gates (exclusions, keyword filter, the
  screen's shields, Tier 1) on each case, so a config or code change that
  would lose a role the owner applied to fails tests/test_app_benchmark.py
  instead of passing silently;
- finds submitted applications in applications/log.md that are not cases
  yet, and suggests a classification from state, never a cause the
  evidence does not show (the owner or a session confirms it into the file);
- prints a report: `python -m src.app_benchmark`.

The scorer is not replayed here: that needs a model call per case. The gate
replay is title-only (descriptions were not kept before the run archive), so
it is a floor: a case reaching "scored" or "screened" can still be dropped
later, one reaching "lost" is lost for certain.
"""
import json
import logging
import re
import sys
from collections import Counter
from pathlib import Path

from . import filters, screen
from .models import Job
from .util import company_key

log = logging.getLogger(__name__)

CASES = Path("eval/applications.json")
LOG = Path("applications/log.md")

# The gate outcomes, worst first.
LOST, EXCLUDED, SCREENED, SCORED = "lost", "excluded", "screened", "scored"


def load(path: Path = CASES) -> dict:
    if not path.exists():
        return {"causes": [], "cases": []}
    return json.loads(path.read_text())


def _clean_title(title: str) -> str:
    """'Director, Product Management, BESS (NX-5353)' -> without the req."""
    return re.sub(r"\s*\((?:req\.?\s*)?[A-Z]{0,3}-?\d[\w-]*\)\s*$", "", title or "", flags=re.I).strip()


def job_for(case: dict, seen: dict) -> Job:
    """The posting as today's gates would meet it: the stored record's
    title, company and source where one exists (employers retitle postings),
    else the application's."""
    rec = seen.get(case.get("record") or "") or {}
    return Job(title=rec.get("title") or _clean_title(case["title"]),
               company=rec.get("company") or case["company"],
               location=rec.get("location", ""), url=rec.get("url") or case.get("url", ""),
               source=rec.get("source", ""))


def gate(job: Job, config: dict) -> str:
    """Where today's deterministic gates send this posting, title only.
    scored: reaches the scorer without the title screen deciding;
    screened: the title screen decides (a model call; it has dropped
    applied-to roles before); excluded: a title exclusion; lost: rejected
    by keyword with no rescue route."""
    if filters.is_excluded(job, config["title_exclusions"]):
        return EXCLUDED
    passes = bool(filters.apply_filters([Job(**vars(job))], config))
    shielded = screen.protected(job, config) or screen.described(job, config)
    tier1 = company_key(job.company) in screen._tier1(config)    # empty while off
    if passes:
        at_target = company_key(job.company) in screen._targets(config)
        return SCORED if shielded or at_target or tier1 else SCREENED
    if shielded or tier1 and filters.rescue_signal(job.title, config):
        return SCORED          # promoted to the scorer unjudged
    if tier1 or filters.rescue_signal(job.title, config):
        return SCREENED
    return LOST


def replay(config: dict, seen: dict, cases: list[dict] | None = None) -> list[dict]:
    cases = load()["cases"] if cases is None else cases
    return [{"id": c["id"], "outcome": c["outcome"], "gate": gate(job_for(c, seen), config)}
            for c in cases]


def replay_both(config: dict, seen: dict) -> dict[str, dict[str, str]]:
    """{case id: {"off": gate, "on": gate}}: today's gates with Tier 1
    screening off and on, to show what turning it on changes."""
    off = {**config, "tier1_permissive": False}
    on = {**config, "tier1_permissive": True}
    return {c["id"]: {"off": gate(job_for(c, seen), off), "on": gate(job_for(c, seen), on)}
            for c in load()["cases"]}


# ---- new applications --------------------------------------------------

def _ids(url: str) -> set[str]:
    """The posting ids in a URL: digit runs of 5+ and UUIDs. Boards serve
    one posting under several paths (Oracle's /CX/ and /CX_1/), so these,
    not the whole URL, identify it."""
    url = (url or "").lower()
    return set(re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", url)
               ) | set(re.findall(r"\d{5,}", url))


def submitted(log_path: Path = LOG) -> list[dict]:
    """Submitted applications in the log, one per URL, earliest date."""
    if not log_path.exists():
        return []
    out: dict[str, dict] = {}
    for line in log_path.read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not re.match(r"\d{4}-\d\d-\d\d$", cells[0]):
            continue
        if not cells[4].lower().startswith("submitted"):
            continue
        out.setdefault(cells[3], {"applied": cells[0], "company": cells[1],
                                  "title": cells[2], "url": cells[3]})
    return list(out.values())


def find_record(app: dict, seen: dict) -> str | None:
    ids = _ids(app["url"])
    if ids:
        for key, rec in seen.items():
            if ids & (_ids(rec.get("url", "")) | _ids(rec.get("apply_url", ""))):
                return key
    title = _clean_title(app["title"]).lower()
    for key, rec in seen.items():
        if (rec.get("title", "").lower() == title
                and app["company"].lower()[:6] in rec.get("company", "").lower()):
            return key
    return None


def suggest(app: dict, seen: dict, screened: dict) -> dict:
    """A suggested classification for an application not yet in the
    benchmark, from what state still shows. Only causes the stored evidence
    proves are suggested; everything else is "Insufficient historical
    evidence" for a person to look into (digest issues and the git history
    of state/ hold more)."""
    key = find_record(app, seen)
    out = {**app, "record": key}
    if key is None:
        return {**out, "suggested": "Insufficient historical evidence",
                "why": "no stored record matches its URL or title"}
    rec = seen[key]
    seen_at = rec.get("first_seen_at") or rec.get("first_seen", "")
    scored_at = (rec.get("scoring_fingerprint") or {}).get("at", "")
    mark = screened.get(key)
    drop_day = mark.split(" | ")[0] if isinstance(mark, str) else ""
    if drop_day and drop_day <= app["applied"]:
        return {**out, "suggested": "Rejected by title screening",
                "why": f"screened_out.json dropped it {drop_day}"}
    if seen_at[:10] > app["applied"]:
        return {**out, "suggested": "Insufficient historical evidence",
                "why": f"first stored {seen_at[:10]}, after the application; whether it was "
                       "fetched and rejected before is in the run archive, if kept"}
    if scored_at and scored_at[:10] <= app["applied"]:
        if rec.get("band") in ("top", "strong"):
            return {**out, "suggested": "Correctly surfaced before application",
                    "why": f"{rec['band']} {rec.get('score')} since {scored_at}"}
        return {**out, "suggested": "Under-ranked by the scorer",
                "why": f"{rec.get('band')} {rec.get('score')} since {scored_at}"}
    return {**out, "suggested": "Insufficient historical evidence",
            "why": f"stored {seen_at[:10]} but rescored {scored_at[:10] or 'never'}; "
                   "its band on the day is in the digests"}


def pending(seen: dict, screened: dict, cases: list[dict] | None = None,
            log_path: Path = LOG) -> list[dict]:
    """Submitted applications not yet in the benchmark, with a suggestion."""
    cases = load()["cases"] if cases is None else cases
    urls = [u for c in cases for u in (c.get("url"), c.get("posting_url")) if u]
    known = set().union(*map(_ids, urls)) if urls else set()
    known_urls = set(urls)
    return [suggest(a, seen, screened) for a in submitted(log_path)
            if a["url"] not in known_urls and not (_ids(a["url"]) & known)]


def weekly(config: dict, seen: dict) -> dict | None:
    """For the Monday digest: applications not yet classified, and cases
    today's gates would lose. None when it cannot be worked out (it never
    holds up the digest)."""
    try:
        return {"pending": pending(seen, screen.load()),
                "lost": [r for r in replay(config, seen) if r["gate"] in (LOST, EXCLUDED)]}
    except Exception as e:  # noqa: BLE001
        log.warning("Application benchmark not checked: %s", e)
        return None


def report(config: dict, seen: dict, screened: dict) -> str:
    data = load()
    cases = data["cases"]
    lines = [f"Application benchmark: {len(cases)} cases"]
    for cause, n in Counter(c["outcome"] for c in cases).most_common():
        lines.append(f"  {n:3}  {cause}")
    events = Counter(e["cause"] for c in cases for e in c.get("events", []))
    if events:
        lines.append("Earlier failures on the way (events):")
        lines += [f"  {n:3}  {cause}" for cause, n in events.most_common()]
    rows = replay(config, seen, cases)
    lines.append("Today's gates (title-only replay): "
                 + ", ".join(f"{g} {n}" for g, n in Counter(r["gate"] for r in rows).most_common()))
    lines += [f"  {r['gate']:9} {r['id']}" for r in rows if r["gate"] != SCORED]
    if new := pending(seen, screened, cases):
        lines.append(f"Not yet in the benchmark: {len(new)}")
        lines += [f"  {a['applied']} {a['company']} | {a['title']}: {a['suggested']} ({a['why']})"
                  for a in new]
    return "\n".join(lines)


def main() -> None:
    config = json.loads(Path("config.json").read_text())
    seen = json.loads(Path("state/seen_jobs.json").read_text())
    print(report(config, seen, screen.load()))


if __name__ == "__main__":
    sys.exit(main())
