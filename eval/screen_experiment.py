"""Offline experiment: does the title screen lose roles that a description
would save? (owner, 2026-12-30; nothing here runs in the daily pipeline)

Three ways past the screen, on postings from saved run archives:
  title    the production screen: title, company, location (run twice, so
           its own sampling noise is known)
  excerpt  the same screen shown a 600-character responsibilities excerpt
  bypass   a fixed rule sends selected roles straight to the scorer

Every posting that any of them keeps is scored by the production scorer, with a
random sample of those all of them drop. Results go to OUT/results.json:
verdicts, bands, and tokens, calls and seconds per approach.

    python -m eval.screen_experiment ARCHIVE_DIR OUT

ARCHIVE_DIR holds run_archive.jsonl.gz files (any depth). Seeded: the same
archives give the same sample.
"""
import gzip
import json
import random
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from src import feedback, filters, screen, triage
from src.models import Job
from src.util import company_key, role_excerpt, shared_text

SEED = 20261231
MIN_DESCRIPTION = 600
EXCERPT = 600
SAMPLE_JUDGED, SAMPLE_UNJUDGED, SAMPLE_DROPPED = 300, 150, 100
EXCERPT_CHUNK = 40
# Where a posting was turned away or kept on its title. Shielded and
# promoted ones never meet the screen, so no approach changes them.
GATED = {"remembered_drop", "screen_drop", "dropped_again", "passed_screen", "rescued", "restored",
         "passed_over", "unjudged", "deferred", "rescue_unjudged"}

# The bypass rule, fixed before any result was seen: a delivery or
# development word and a level in the title, no function she does not want,
# and two mentions of new power or data center projects in the text.
DOMAIN = re.compile(
    r"\b(power (plant|generation|project|island|infrastructure)s?|gas[- ]fired|combined[- ]cycle|ccgt|"
    r"simple[- ]cycle|peaker|(gas|combustion|steam) turbines?|reciprocating engines?|fuel cells?|"
    r"on-?site (power|generation)|behind-the-meter|new generation|"
    r"data ?cent(er|re)s? (campus|development|construction|project|site|build|portfolio)\w*|"
    r"interconnection|substations?)\b", re.I)
WORK = re.compile(
    r"\b(project|program|development|construction|commissioning|procurement|owner'?s|delivery|"
    r"pre-?construction|site|land|permitting|interconnection|design management|due diligence|"
    r"infrastructure|generation|epc|equipment|sourcing|capital projects?)\b", re.I)
LEVEL = re.compile(
    r"\b(director|manager|lead|leader|head|vp|vice president|principal|senior|sr|president|chief|"
    r"project engineer|developer|management|executive|partner|representative)\b", re.I)
UNWANTED = re.compile(
    r"\b(sales|business development|account|marketing|safety|hse|ehs|controls|software|r&d|"
    r"assistant|associate|analyst|intern|technician|superintendent|superviso?r|field|bid|recruit\w*|"
    r"human resources|legal|counsel|finance|financial|accounting|reliability|maintenance|operations)\b", re.I)

INTRO = """using ONLY each posting's
title, company and location (no description is available at this stage)."""
INTRO_EXCERPT = """using each posting's
title, company, location and a short excerpt of its description."""
EXCERPT_RULE = """
The excerpt outranks the title. Where it shows what the role is
responsible for, judge that work against the candidate's profile: KEEP a
role whose described work the profile wants, whatever STEP 3 says about
its title, and DROP one whose described work the profile rejects, however
senior or on-topic its title. Where the excerpt says nothing about the
work, use the steps below on the title.

Work these steps IN ORDER"""


def excerpt_prompt() -> str:
    p = screen.PROMPT
    for old, new in ((INTRO, INTRO_EXCERPT), ("\nWork these steps IN ORDER", EXCERPT_RULE),
                     ("(number | title | company | location)", "(number | title | company | location | excerpt)")):
        assert p.count(old) == 1, old
        p = p.replace(old, new)
    return p


def bypass(title: str, description: str) -> bool:
    return bool(WORK.search(title) and LEVEL.search(title) and not UNWANTED.search(title)
                and len(DOMAIN.findall(description)) >= 2)


def load(root: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """{id: fullest row}, {id: its path the first time it was seen}."""
    rows, first = {}, {}
    files = sorted(root.rglob("run_archive.jsonl.gz"),
                   key=lambda f: json.loads(gzip.open(f, "rt").readline())["run"])
    for f in files:
        for line in gzip.open(f, "rt", encoding="utf-8"):
            r = json.loads(line)
            first.setdefault(r["job_id"], r["path"])
            if len(r["description"]) >= len(rows.get(r["job_id"], r)["description"]):
                rows[r["job_id"]] = r
    print(f"{len(files)} archives, {len(rows)} postings")
    return rows, first


def population(rows: dict, first: dict, config: dict) -> dict[str, list[dict]]:
    """One posting per company and title, in three strata: text on her
    domain; other titles the screen judges today; and titles it never asks
    about (keyword rejects with no rescue signal)."""
    seen, out = set(), {"domain": [], "judged": [], "unjudged": []}
    for k, r in rows.items():
        key = (company_key(r["company"]), re.sub(r"[^a-z0-9]+", " ", r["title"].lower()).strip())
        if first[k] not in GATED or len(r["description"]) < MIN_DESCRIPTION or key in seen:
            continue
        seen.add(key)
        r = {**r, "first_path": first[k],
             "judged_today": r["keyword"] == "pass" or filters.rescue_signal(r["title"], config)}
        out["domain" if len(DOMAIN.findall(r["description"])) >= 2 else
            "judged" if r["judged_today"] else "unjudged"].append(r)
    return out


USAGE: dict[str, dict] = {}
_lock = threading.Lock()


def call(label: str, prompt: str, model: str) -> str:
    """triage._run_claude, with the tokens and time counted under `label`."""
    t = time.monotonic()
    done = subprocess.run(["claude", "-p", "--model", model, "--output-format", "json"],
                          input=prompt, capture_output=True, text=True, timeout=900)
    if done.returncode != 0:
        raise RuntimeError(f"claude exited {done.returncode}: {(done.stderr or done.stdout)[-300:]}")
    reply = json.loads(done.stdout)
    if reply.get("is_error"):
        raise RuntimeError(str(reply.get("result"))[:300])
    u = reply.get("usage") or {}
    with _lock:
        s = USAGE.setdefault(label, {"calls": 0, "seconds": 0.0, "input": 0, "cache_read": 0,
                                     "cache_write": 0, "output": 0, "list_price_usd": 0.0})
        for k, v in (("calls", 1), ("seconds", time.monotonic() - t), ("input", u.get("input_tokens", 0)),
                     ("cache_read", u.get("cache_read_input_tokens", 0)),
                     ("cache_write", u.get("cache_creation_input_tokens", 0)),
                     ("output", u.get("output_tokens", 0)), ("list_price_usd", reply.get("total_cost_usd") or 0)):
            s[k] = round(s[k] + v, 4)
    return reply["result"]


def judge(label: str, jobs: list[Job], chunk: int, prompt: str, line) -> dict[str, bool]:
    profile, out = triage.PROFILE.read_text(), {}

    def ask(batch: list[Job]) -> None:
        postings = "\n".join(line(n, j) for n, j in enumerate(batch, 1))
        try:
            got = screen._read(call(label, prompt.format(profile=profile, count=len(batch), postings=postings),
                                    screen.SCREEN_MODEL), batch)
        except Exception as e:  # noqa: BLE001 - reported as unanswered
            print(f"{label}: a call failed: {e}")
            return
        with _lock:
            out.update(got)
    for left in (jobs, None):
        todo = left if left is not None else [j for j in jobs if j.job_id not in out]
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(ask, [todo[i:i + chunk] for i in range(0, len(todo), chunk)]))
    print(f"{label}: {len(out)} of {len(jobs)} answered, {sum(out.values())} kept")
    return out


def main(archives: str, out_dir: str) -> int:
    config = json.loads(Path("config.json").read_text())
    rows, first = load(Path(archives))
    triage.SHARED = shared_text([Job(**{k: r[k] or "" for k in ("title", "company", "location", "url",
                                                              "source", "description")}) for r in rows.values()])
    strata = population(rows, first, config)
    rng = random.Random(SEED)
    picked = {"domain": strata["domain"],
              "judged": rng.sample(strata["judged"], min(SAMPLE_JUDGED, len(strata["judged"]))),
              "unjudged": rng.sample(strata["unjudged"], min(SAMPLE_UNJUDGED, len(strata["unjudged"])))}
    sizes = {s: {"population": len(strata[s]), "sampled": len(picked[s])} for s in strata}
    print(sizes)
    cases = [{**r, "stratum": s} for s, rs in picked.items() for r in rs]
    rng.shuffle(cases)
    jobs = [Job(title=r["title"], company=r["company"], location=r["location"], url=r["url"],
                source=r["source"], description=r["description"], key=r["job_id"]) for r in cases]
    head = lambda n, j: f"{n} | {j.title[:90]} | {j.company[:40]} | {j.location[:40]}"  # noqa: E731
    text = lambda j: " ".join(role_excerpt(  # noqa: E731
        j.description, EXCERPT, triage.SHARED.get(company_key(j.company), frozenset())).split())
    verdicts = {
        "title": judge("title", jobs, screen.CHUNK, screen.PROMPT, head),
        "title_again": judge("title_again", jobs, screen.CHUNK, screen.PROMPT, head),
        "excerpt": judge("excerpt", jobs, EXCERPT_CHUNK, excerpt_prompt(),
                         lambda n, j: f"{head(n, j)} | {text(j)}"),
        "bypass": {j.job_id: bypass(j.title, j.description) for j in jobs},
    }
    kept = {i for v in verdicts.values() for i, keep in v.items() if keep}
    dropped = [j for j in jobs if j.job_id not in kept]
    control = {j.job_id for j in rng.sample(dropped, min(SAMPLE_DROPPED, len(dropped)))}
    to_score = [j for j in jobs if j.job_id in kept | control]
    print(f"scoring {len(to_score)}: {len(kept)} kept by any approach, {len(control)} of the {len(dropped)} dropped by all")
    triage._run_claude = lambda prompt, model: call("scorer", prompt, model)
    feedback_text = Path("feedback.md").read_text() if Path("feedback.md").exists() else ""
    feedback_text = re.sub(r"<!--.*?-->", "", feedback_text, flags=re.S)
    chunks = [to_score[i:i + triage.CHUNK] for i in range(0, len(to_score), triage.CHUNK)]
    scores: dict[str, dict] = {}
    with ThreadPoolExecutor(3) as pool:
        for got in pool.map(lambda c: triage.score(c, feedback_text), chunks):
            scores.update(got)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({
        "seed": SEED, "strata": sizes, "usage": USAGE,
        "cases": [{k: r[k] for k in ("job_id", "title", "company", "location", "url", "source", "date_posted",
                                     "keyword", "first_path", "judged_today", "stratum", "description")}
                  | {"verdicts": {a: v.get(r["job_id"]) for a, v in verdicts.items()},
                     "control": r["job_id"] in control, "score": scores.get(r["job_id"])}
                  for r in cases]}, indent=1) + "\n")
    print(json.dumps(USAGE, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
