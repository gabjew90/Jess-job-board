"""Claude triage: score new postings for fit.

Runs headless Claude Code (`claude -p`), authenticated in CI via the
CLAUDE_CODE_OAUTH_TOKEN repo secret (minted with `claude setup-token`) —
subscription usage, no API key. Scoring uses Sonnet — the calibration
rules in feedback.md (seniority from described scope, not title) are
judgment calls a stronger model gets right more often, and the volume
(~50 postings a run, batched) keeps it cheap. The title screen
(screen.py) uses Haiku.

Cost hygiene: the whole step is skipped when there are no new postings and
scoring is batched (CHUNK jobs per call).
"""
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

from .models import Job
from .util import company_key, role_excerpt

log = logging.getLogger(__name__)

PROFILE = Path("profile.md")
CHUNK = 40
# Pinned model versions (CLI aliases like "haiku" drift across releases);
# override via env for experiments.
SCORE_MODEL = os.environ.get("JOBWATCH_SCORE_MODEL", "claude-sonnet-5")

# Bands make the four real decisions (archive / hide / show / rank)
# explicit instead of manufacturing 0-100 precision nobody uses. The
# mapped scores keep config thresholds (archive <25, digest floor 40,
# coverage >=70) working unchanged.
BAND_SCORE = {"top": 90, "strong": 75, "possible": 55, "weak": 35, "misfit": 15}
BAND_ORDER = ["misfit", "weak", "possible", "strong", "top"]

SCORE_PROMPT = """You are a job-fit triage assistant. Classify each posting below into ONE
fit band for this candidate:

{profile}
{feedback}

Bands (apply the profile's guidance; where it gives numeric ranges they map
as: 85+ = top, 70-84 = strong, 55-69 = possible, 40-54 = weak, <40 = misfit):
- top: unambiguous target role — a "Score HIGH" category at the right seniority
- strong: solid fit — HIGH category with minor gaps, or a stated secondary sweet spot
- possible: plausible fit with real gaps (adjacent domain, uncertain seniority or scope)
- weak: marginal relevance to the candidate's targets
- misfit: out of scope

Return ONLY a JSON array, no prose, one object per posting:
{{"job_id": "...", "band": "top|strong|possible|weak|misfit",
  "rationale": "one sentence", "seniority_match": true/false,
  "pay": "...", "work_mode": "..."}}

rationale = one plain sentence of at most 25 words, written for the job
seeker who reads it on the board: what the job actually is, then the one
fact that decides its band. Example: "Owner's PM for a new combined-cycle
gas plant in Ohio; runs the EPC contract through commercial operation."
Do not mention the profile, its rules or section names, bands, scores,
"the candidate", "his" or "her"; do not restate the title; join clauses
with a comma or a semicolon, not a dash or a slash (hyphenated terms such
as combined-cycle are fine).

{seniority}

pay = the salary/compensation range exactly as stated in the posting text,
compact (e.g. "$153,000–$180,000/yr"); "" if the posting doesn't state pay.
work_mode = "onsite", "hybrid", or "remote" ONLY if the posting says so or
it is unambiguous; "" otherwise. Never guess either field.

Postings:
{postings}"""

SENIORITY_DEFAULT = """seniority_match = false when the role is below (or far above) the level
the profile's seniority calibration targets, e.g. technician, junior or
trade roles."""

# Config "stretch_roles" (owner, 2026-12-18; Job-watcher only): a role above
# the target level is a stretch, not a mismatch. The default above marked
# it a mismatch, and finalize() capped it at weak, below the digest floor:
# 23 records were buried that way, among them a VP of a BESS business and a
# VP of data center product. Below-level roles keep the cap.
SENIORITY_STRETCH = """seniority_match = false ONLY when the role is below the level the
profile's seniority calibration targets, e.g. technician, junior,
entry-level or trade roles. A role above that level (director, VP,
general manager, head of a business unit or product line) is a stretch,
not a mismatch: seniority_match = true, and its band follows the
profile's rules for its function and domain, so an executive role outside
the candidate's function or domain still bands low. Begin the rationale of a stretch
role with "Stretch:"."""

# Set from config "stretch_roles" by the caller (main, eval_runner).
STRETCH = False


def _seniority() -> str:
    return SENIORITY_STRETCH if STRETCH else SENIORITY_DEFAULT


def available() -> bool:
    return shutil.which("claude") is not None


def _run_claude(prompt: str, model: str) -> str:
    result = subprocess.run(
        ["claude", "-p", "--model", model, "--output-format", "json"],
        input=prompt, capture_output=True, text=True, timeout=900,
    )
    if result.returncode != 0:
        hint = ("" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
                else " (CLAUDE_CODE_OAUTH_TOKEN is not set — add it as a repo "
                     "secret, see README)")
        raise RuntimeError(
            f"claude exited {result.returncode}{hint}: "
            f"{(result.stderr or result.stdout)[-500:]}")
    payload = json.loads(result.stdout)
    if payload.get("is_error"):
        raise RuntimeError(f"claude error result: {str(payload.get('result'))[:500]}")
    return payload["result"]


def _parse_json(text: str) -> list[dict]:
    """The result items in a model reply: every top-level JSON array whose
    items are all objects carrying a "job_id", in order. Text around them
    (a note, a code fence, brackets of its own) is ignored, and arrays
    nested inside one already taken are skipped. Raises when no such array
    is found, with the last decode error, so the chunk is logged as failed
    instead of passing as scored."""
    decoder = json.JSONDecoder()
    items: list[dict] = []
    last_error = ""
    pos = text.find("[")
    while pos != -1:
        try:
            value, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as e:
            last_error = f"{e.msg} at char {e.pos}"
            pos = text.find("[", pos + 1)
            continue
        if (isinstance(value, list) and value
                and all(isinstance(x, dict) and "job_id" in x for x in value)):
            items += value
            pos = text.find("[", end)   # skip anything nested inside it
        else:
            pos = text.find("[", pos + 1)
    if not items:
        raise ValueError(f"no result array in response ({last_error or 'none found'}): {text[:200]}")
    return items


# The code-side scoring policy. The model answers a band; the band that
# ships is this function applied to that answer. It lives here, not in
# main.py, so the eval grades what production serves — while the cap was
# in main.py the eval graded an intermediate band no record ever carried.
# Bump POLICY_VERSION when this policy changes, so scoring_fingerprint
# distinguishes records scored under it. 2: the excerpt follows the job, not
# the first marker (2026-12-16).
SENIORITY_CAP = "weak"
POLICY_VERSION = 2


def pay_cap(rec: dict, floor: float) -> bool:
    """Owner policy (2026-11-22, config "pay_floor"): a role whose posted
    pay tops out below the floor bands possible at most. Applied to stored
    records each run, so it holds after a re-score; an owner's verdict is
    never capped, and neither is a single posted figure. Returns True when
    the record was capped."""
    from .state import has_range
    from .util import pay_max_yearly
    # A range only: a single figure ("$162,700") is often the bottom of an
    # unstated range, so it says nothing about where the pay tops out.
    top = pay_max_yearly(rec.get("pay", "")) if has_range(rec.get("pay", "")) else None
    below = bool(floor) and top is not None and top < floor
    if rec.get("pay_capped") and not below:
        # The floor was lowered or removed, or the pay changed: restore.
        rec.update(band=rec["pay_capped"], score=BAND_SCORE[rec["pay_capped"]])
        rec.pop("pay_capped")
        return False
    if (not below or rec.get("band") not in ("top", "strong")
            or (rec.get("scoring_fingerprint") or {}).get("owner")):
        return False
    rec["pay_capped"] = rec["band"]
    rec.update(band="possible", score=BAND_SCORE["possible"])
    return True


def finalize(result: dict, title: str = "") -> dict:
    """Apply the code-side policy to one model result, in place.

    Seniority coupling is enforced here rather than in the prompt: a
    posting the model marked a seniority mismatch cannot band above weak,
    whatever fit it otherwise shows.
    """
    if (not result.get("seniority_match")
            and BAND_ORDER.index(result["band"]) > BAND_ORDER.index(SENIORITY_CAP)):
        log.info("Seniority cap: %r %s -> %s", title[:45], result["band"],
                 SENIORITY_CAP)
        result["band"] = SENIORITY_CAP
        result["score"] = BAND_SCORE[SENIORITY_CAP]
    return result


def score(new_jobs: list[Job], feedback_text: str = "") -> dict[str, dict]:
    """Return {job_id: {score, rationale, seniority_match, pay, work_mode}}."""
    if not new_jobs:
        return {}
    if not available():
        log.warning("claude CLI not found; skipping triage.")
        return {}
    log.info("Scoring with model %s", SCORE_MODEL)
    profile = PROFILE.read_text()
    feedback = (f"\nThe candidate has given feedback on past results — honor it "
                f"and generalize from the reasons given:\n{feedback_text}\n"
                if feedback_text.strip() else "")
    results: dict[str, dict] = {}
    for i in range(0, len(new_jobs), CHUNK):
        chunk = new_jobs[i:i + CHUNK]
        try:
            results.update(_score_chunk(chunk, profile, feedback))
            # A model occasionally omits an item from the array. One retry
            # on just the omissions, instead of leaving them for next run's
            # rescue pass (and failing the eval outright).
            missing = [j for j in chunk if j.job_id not in results]
            if missing and len(missing) < len(chunk):
                log.info("Retrying %d posting(s) omitted from the response", len(missing))
                results.update(_score_chunk(missing, profile, feedback))
            log.info("Triage chunk %d-%d scored (%d results)",
                     i + 1, i + len(chunk), len(results))
        except Exception as e:  # noqa: BLE001 - a failed chunk shouldn't kill the run
            log.warning("TRIAGE FAILURE on chunk %d-%d: %s", i + 1, i + len(chunk), e)
    titles = {j.job_id: j.title for j in new_jobs}
    for job_id, result in results.items():
        finalize(result, titles.get(job_id, ""))
    return results


def gap(a: str, b: str) -> int:
    """How many bands `b` sits below `a` (negative when above)."""
    return BAND_ORDER.index(a) - BAND_ORDER.index(b)


def confirm_drops(jobs: list[Job], scores: dict[str, dict], prior: dict[str, dict],
                  feedback_text: str = "") -> int:
    """Re-score once each job whose new band sits two or more bands below
    its prior top, strong or possible band (a possible record dropping that
    far lands in misfit and is archived), and keep the median of the prior band and
    the two results, so one sampled answer cannot bury a top fit while a
    drop that repeats is kept. When the prior band is the median, the second
    answer reached it or better, so its rationale stands with that band.
    `prior` maps job_id to the record before this run (its "band" is read).
    Returns how many jobs were re-scored."""
    def was(jid: str) -> str:
        return (prior.get(jid) or {}).get("band", "")

    dropped = [j for j in jobs if j.job_id in scores and was(j.job_id) in ("top", "strong", "possible")
               and gap(was(j.job_id), scores[j.job_id]["band"]) >= 2]
    if not dropped:
        return 0
    second = score(dropped, feedback_text)
    for j in dropped:
        old, first, again = prior[j.job_id], scores[j.job_id], second.get(j.job_id)
        if again is None:
            continue
        ranked = sorted([(BAND_ORDER.index(old["band"]), 0), (BAND_ORDER.index(first["band"]), 1),
                         (BAND_ORDER.index(again["band"]), 2)])
        pick = ranked[1][1]
        if pick == 2:
            scores[j.job_id] = again
        elif pick == 0:   # the second answer backs the prior band (or better): keep that band
            scores[j.job_id] = {**again, "band": old["band"], "score": BAND_SCORE[old["band"]]}
        log.info("Drop check: %r %s -> %s, again %s; kept %s", j.title[:45], old["band"],
                 first["band"], again["band"], scores[j.job_id]["band"])
    return len(dropped)


# Each company's boilerplate, from this run's postings (util.shared_text).
# main.py fills it; empty, excerpts rely on the role markers alone.
SHARED: dict[str, set[str]] = {}


def _excerpt(job: Job) -> str:
    return role_excerpt(job.description, 1500, SHARED.get(company_key(job.company), frozenset()))


def _score_chunk(chunk: list[Job], profile: str, feedback: str) -> dict[str, dict]:
    postings = "\n\n".join(
        f"job_id: {j.job_id}\ntitle: {j.title}\ncompany: {j.company}\n"
        f"location: {j.location}\ndescription: {_excerpt(j)}"
        for j in chunk
    )
    raw = _run_claude(SCORE_PROMPT.format(profile=profile, feedback=feedback,
                                          seniority=_seniority(), postings=postings), SCORE_MODEL)
    out: dict[str, dict] = {}
    for item in _parse_json(raw):
        band = str(item.get("band", "")).lower().strip()
        if band not in BAND_SCORE:
            log.warning("Invalid band %r for %s — left unscored",
                        band, item.get("job_id"))
            continue  # unscored records get rescued next run
        mode = str(item.get("work_mode", "")).lower()
        out[str(item["job_id"])] = {
            "band": band,
            "score": BAND_SCORE[band],
            "rationale": str(item.get("rationale", "")),
            "seniority_match": bool(item.get("seniority_match", False)),
            "pay": str(item.get("pay", "") or ""),
            "work_mode": mode if mode in ("onsite", "hybrid", "remote") else "",
        }
    return out


PICK_PROMPT = """You are choosing which of today's lesser job matches are worth a
candidate's time. All were already rated "possible"; none is a strong fit.

{profile}

Pick the {n} most relevant to this candidate, best first. Judge the work
itself (function, domain, scope and seniority) against the profile. How
recently a job was posted does not matter. Prefer different employers when
two are equally relevant.

Return ONLY a JSON array, no prose, with exactly {n} objects, best first.
job_id is the number the job's line starts with:
[{{"job_id": 4}}, ...]

Jobs (number | title | company | location | pay | what it is):
{jobs}"""


def most_relevant(records: list[dict], n: int) -> list[dict]:
    """The `n` records closest to the profile, best first, or [] when the
    model is unavailable or its answer is unusable (the caller then uses
    notify.relevance). One call per digest. Every record here is in one band
    and so has one score, which cannot order them. The bands stay as they
    are."""
    if n <= 0 or len(records) <= n:
        return []
    if not available():
        return []
    line = lambda k, r: " | ".join(" ".join(str(x or "").split())[:cap] for x, cap in (  # noqa: E731
        (k, 4), (r.get("title"), 100), (r.get("company"), 40), (r.get("location"), 40),
        (r.get("pay"), 40), (r.get("rationale"), 260)))
    try:
        raw = _run_claude(PICK_PROMPT.format(
            profile=PROFILE.read_text(), n=n,
            jobs="\n".join(line(k, r) for k, r in enumerate(records, 1))), SCORE_MODEL)
        numbers = list(dict.fromkeys(int(x["job_id"]) for x in _parse_json(raw)))
        picks = [records[k - 1] for k in numbers if 1 <= k <= len(records)][:n]
    except Exception as e:  # noqa: BLE001 - the digest goes out either way
        log.warning("Possible matches not ranked by the model: %s", e)
        return []
    if len(picks) < n:
        log.warning("Possible matches: the model named %d of %d", len(picks), n)
        return []
    return picks


def scoring_fingerprint(feedback_text: str) -> dict:
    """Provenance stamped on every scored record: which model, when, a hash
    of the fully resolved rubric (profile.md + feedback file + open feedback
    issues), and a hash of the code-side regime (prompt, band scale, policy).
    Two records with different fingerprints were scored under different
    regimes and are not directly comparable. The rubric hash alone was not
    enough: editing the prompt or the seniority cap changed what a band
    meant while leaving the fingerprint identical."""
    import hashlib
    from datetime import datetime, timezone
    rubric = PROFILE.read_text() + "\n" + feedback_text
    policy = "\n".join([SCORE_PROMPT, str(POLICY_VERSION), SENIORITY_CAP,
                        json.dumps(BAND_SCORE, sort_keys=True)]
                       + ([SENIORITY_STRETCH] if STRETCH else []))
    return {
        "model": SCORE_MODEL,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "rubric": hashlib.sha1(rubric.encode()).hexdigest()[:10],
        "policy": hashlib.sha1(policy.encode()).hexdigest()[:10],
    }
