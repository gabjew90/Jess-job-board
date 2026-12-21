"""Independent evaluation sample: a few postings a week, drawn at random
across the bands, that the owner grades with one tap ("would I want to see
this?").

The application benchmark (eval/applications.json) is made of roles the
owner chose to apply to, and rules get tuned against it; measured on it
alone, the ranking would look better each time it was fitted to it. This
sample is drawn without regard to applications or feedback, and its grades
never reach the scorer: the issues it opens are titled "eval:" and carry
the label `eval-sample`, not `feedback`, so feedback.load ignores them.
What it measures:

- precision per band: the share of top and strong postings graded "yes";
- under-ranking: the share of possible, weak and misfit postings graded
  "yes", the roles the board buried.

Off unless config "eval_sample_size" is set (Jess: 5-10 a week, see
docs/evaluation.md). The draw is seeded by ISO week, so every run in a week
shows the same postings.
"""
import json
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

# Weakest first: buried roles are the misses, and a small sample must
# reach them.
STRATA = ("weak", "possible", "strong", "misfit", "top")
LABEL = "eval-sample"
BODY = ("Eval: {grade}\n\nTap Create to send. A word on why helps, but is not needed.\n\n"
        "---\n<!-- eval-job: {job_id} -->\nShown as {band}, week {week}.")


def week(now: datetime) -> str:
    y, w, _ = now.isocalendar()
    return f"{y}-W{w:02d}"


def draw(seen: dict, size: int, now: datetime, days: int = 7) -> list[dict]:
    """Up to `size` records first seen in the last `days` days, spread
    round-robin over STRATA, random within each, the same all week. Left
    out: postings the owner already acted on (applied, a verdict, hidden)."""
    if size <= 0:
        return []
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    pools: dict[str, list[tuple[str, dict]]] = {b: [] for b in STRATA}
    for key, r in sorted(seen.items()):
        if (r.get("first_seen", "") >= since and r.get("band") in pools
                and not (r.get("applied") or r.get("verdicts_applied") or r.get("hidden")
                         or r.get("owner_notes"))):
            pools[r["band"]].append((key, r))
    rng = random.Random(week(now))
    for b in STRATA:
        rng.shuffle(pools[b])
    out = []
    while len(out) < size and any(pools.values()):
        for b in STRATA:
            if pools[b] and len(out) < size:
                key, r = pools[b].pop()
                out.append({**r, "_id": key})
    return out


def grade_url(repo: str, rec: dict, grade: str, now: datetime) -> str:
    title = f"eval: {rec.get('title', '')[:70]} @ {rec.get('company', '')[:40]}"
    body = BODY.format(grade=grade, job_id=rec.get("_id", ""), band=rec.get("_shown") or rec.get("band", "?"),
                       week=week(now))
    return (f"https://github.com/{repo}/issues/new?labels={LABEL}"
            f"&title={quote(title)}&body={quote(body)}")


def tally(issues: list[dict], authors=()) -> dict[str, dict[str, int]]:
    """{band: {"yes": n, "no": n}} from eval issues by the owner, a
    collaborator or one of `authors` (config "feedback_authors"); the last
    grade per posting and track counts."""
    from .feedback import TRUSTED
    last: dict[tuple, tuple[str, str]] = {}
    for i in sorted(issues, key=lambda i: i.get("created_at", "")):
        if (i.get("author_association") not in TRUSTED
                and (i.get("user") or {}).get("login") not in set(authors)):
            continue
        body = i.get("body") or ""
        grade = re.search(r"^Eval:\s*(yes|no)\b", body, re.M | re.I)
        job = re.search(r"<!-- eval-job: (\S+) -->", body)
        band = re.search(r"Shown as ([\w:/-]+)", body)
        if grade and job and band:
            track = band.group(1) if ":" in band.group(1) else "A"
            last[job.group(1), track] = (band.group(1), grade.group(1).lower())
    out: dict[str, dict[str, int]] = {}
    for band, grade in last.values():
        out.setdefault(band, {"yes": 0, "no": 0})[grade] += 1
    return out


def report(counts: dict[str, dict[str, int]]) -> str:
    lines = []
    bands = ("top", "strong", "possible", "weak", "misfit")
    for band in (*bands, *sorted(set(counts) - set(bands))):   # then tracks B and C
        c = counts.get(band)
        if c:
            n = c["yes"] + c["no"]
            lines.append(f"{band:22} {c['yes']}/{n} wanted ({100 * c['yes'] // n}%)")
    return "\n".join(lines) or "No graded sample yet."


def main() -> None:
    """Print the tally from the repo's eval issues (needs GITHUB_TOKEN and
    GITHUB_REPOSITORY), or of a JSON list of issues on stdin with `-`."""
    import requests
    if sys.argv[1:] == ["-"]:
        issues = json.load(sys.stdin)
    else:
        repo = os.environ["GITHUB_REPOSITORY"]
        issues, page = [], 1
        while True:
            resp = requests.get(f"https://api.github.com/repos/{repo}/issues",
                                params={"state": "all", "per_page": 100, "page": page},
                                headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"},
                                timeout=30)
            resp.raise_for_status()
            issues += resp.json()
            if len(resp.json()) < 100:
                break
            page += 1
    # By title: some clients drop `labels=` from a new-issue URL.
    from pathlib import Path
    authors = json.loads(Path("config.json").read_text()).get("feedback_authors", [])
    print(report(tally([i for i in issues if (i.get("title") or "").startswith("eval:")],
                       authors)))


if __name__ == "__main__":
    main()
