"""Title screen: a cheap model pass over NEW postings before the keyword
filter has the last word.

The keyword filter is a recall-first gate — historically 71% of what it
passed was banded weak/misfit by the full scorer, and what it rejected was
never seen by anyone. This pass judges title + company + location for every
posting not yet in state, in one batched call per ~120 titles:

- a KEEP rescues a posting the keyword filter rejected (flat titles at
  target-domain employers, "Senior Director, Development" at a developer)
- a DROP removes a posting the keyword filter passed (technicians and
  junior engineers with "electrical" in the title)

Only obvious misfits are dropped; ambiguity keeps, because the full scorer
reads the description next. Drops are remembered in state/screened_out.json
so a title is judged once, not every run, and a remembered drop is binding
on every later run, except for roles already tracked and keyword passes at a
target employer (see `apply`). Without the claude CLI (local runs), the
keyword filter's decision stands unchanged.

Only titles whose verdict can change something are judged: a keyword
reject with no `rescue_title_keywords` signal is never rescued, and a
keyword pass at a target employer is never dropped.
"""
import json
import logging
import os
import random
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import filters, triage
from .models import Job
from .state import Tracked
from .util import company_key

log = logging.getLogger(__name__)

FILE = Path("state/screened_out.json")
RETENTION_DAYS = 60
CHUNK = 120
# Each `claude -p` call costs ~2 minutes of wall clock whatever its size,
# so a backlog (a newly added 2,000-posting board; the first run judged
# 4,641 titles in 89 minutes) is worked off across runs, not in one.
MAX_JUDGED_PER_RUN = 600
AUDIT_PASSED_OVER = 3   # titles turned away unjudged that join the weekly audit's pool
SCREEN_MODEL = os.environ.get("JOBWATCH_SCREEN_MODEL", "claude-haiku-4-5-20251001")

PROMPT = """You are screening job postings for a candidate, using ONLY each posting's
title, company and location (no description is available at this stage).

{profile}

Work these steps IN ORDER for each posting and stop at the first one that
applies. The steps are a procedure, not a list of preferences: once a step
decides, the later steps do not get a say.

STEP 1 — Does the title name executive or head-of scope (VP, SVP, Vice
President, Head, Chief, Director, Principal, or "<area> Leader"/"Lead of
<area>") over anything in the candidate's domains — energy, power, grid,
interconnection, battery storage, datacenter infrastructure, energy
finance, or AI applied to energy? KEEP, and skip STEP 3 entirely. At this
level the title names someone who owns the area rather than works in it,
so "VP, Facilities Engineering & Critical Infrastructure" keeps even
though "Building Engineer" drops, and "Digital Infrastructure Power
Leader" keeps even at a company outside the industry.

STEP 2 — Is it a senior product, program, strategy, development,
procurement or investment role in those domains? KEEP, and skip STEP 3.
This covers a flat "Program Manager", "Technical Program Manager" or
"Development Manager" at a datacenter, storage, utility, energy or AI
infrastructure company, where the title understates the scope; and
engineering titles that carry development, product or commercial
ownership ("Project Development Engineer, Solar and BESS"), which are
deal-side roles rather than bench engineering.

STEP 3 — Otherwise DROP clear misfits: trades, field, technician,
construction crew, commissioning, facilities-operations and O&M roles
(operating a site's building systems — but NOT operating an energy or
power portfolio: "Manager, Energy Operations" at a datacenter, utility
or energy company runs supply, procurement and the grid interface, which
is domain work and keeps);
supervisors and superintendents; junior, entry-level, intern, associate,
coordinator, analyst; hands-on individual-contributor engineering of any
discipline (electrical, mechanical, controls, reliability, project,
design, firmware, software, network, RTL, validation, "subject matter
expert"); quota-carrying sales and account management; HR, recruiting,
legal, finance, accounting, marketing, admin; and roles in unrelated
industries.

STEP 4 — Anything still undecided: KEEP if the title fits a domain but is
ambiguous about level, because the next pass reads the full description.
DROP if the title says nothing about the domain AND nothing about
leadership scope.

Return ONLY a JSON array, no prose, with exactly {count} objects: one for
every posting, in order, the drops as well as the keeps. job_id is the
number the posting's line starts with, title the first three words of that
posting's title, copied exactly:
[{{"job_id": 1, "title": "Director, Power Infrastructure", "keep": true}},
 {{"job_id": 2, "title": "Field Service Technician", "keep": false}}, ...]

Postings (number | title | company | location):
{postings}"""


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _mark(j: Job) -> str:
    """A remembered verdict: the date first, so retention still compares
    it as a date, then the title and company, so a drop can be audited."""
    return f"{_today()} | {j.title[:90]} @ {j.company[:40]}"


def _targets(config: dict) -> set[str]:
    return {company_key(c) for c in config.get("target_employers", [])}


def load() -> dict:
    if FILE.exists():
        return json.loads(FILE.read_text())
    return {}


def save(screened: dict) -> None:
    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    screened = {k: v for k, v in screened.items() if v >= cutoff}
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps(screened, indent=0, sort_keys=True) + "\n")


def _letters(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _read(raw: str, chunk: list[Job]) -> dict[str, bool]:
    """{job_id: keep} for the postings a reply answered. Postings go by line
    number: the model miscopied 16-character ids, and sometimes listed only
    the keeps (2026-12-15: 35 answers for 120 titles, all keeps). Each
    answer repeats the start of its title, so one that slipped a line is
    caught. Unanswered: anything but true or false, a title that does not
    match its number, and a number answered both ways."""
    by_number = {str(n): j for n, j in enumerate(chunk, 1)}
    said: dict[str, set] = {}
    for item in triage._parse_json(raw):
        j = by_number.get(str(item["job_id"]).strip())
        start = _letters(item.get("title"))
        if (j and isinstance(item.get("keep"), bool)
                and _letters(j.title).startswith(start) and (start or not _letters(j.title))):
            said.setdefault(j.job_id, set()).add(item["keep"])
    return {job_id: keeps.pop() for job_id, keeps in said.items() if len(keeps) == 1}


def judge(jobs: list[Job]) -> dict[str, bool]:
    """{job_id: keep}. Postings a reply left out are asked about once more;
    those of a call that failed or timed out are not, so a stalled model
    cannot double the wait. One still without a verdict is absent: `apply`
    then scores a keyword pass unscreened, and leaves a keyword reject for
    the next run."""
    if not jobs or not triage.available():
        return {}
    profile = triage.PROFILE.read_text()
    verdicts: dict[str, bool] = {}

    def ask(batch: list[Job]) -> list[Job]:
        """Returns the postings a reply arrived for but did not answer."""
        left_out = []
        for i in range(0, len(batch), CHUNK):
            chunk = batch[i:i + CHUNK]
            postings = "\n".join(
                f"{n} | {j.title[:90]} | {j.company[:40]} | {j.location[:40]}"
                for n, j in enumerate(chunk, 1))
            try:
                raw = triage._run_claude(PROMPT.format(
                    profile=profile, count=len(chunk), postings=postings), SCREEN_MODEL)
            except Exception as e:  # noqa: BLE001 - keyword filter stands for this chunk
                log.warning("SCREEN FAILURE on chunk %d-%d: %s", i + 1, i + len(chunk), e)
                continue
            try:
                verdicts.update(_read(raw, chunk))
            except Exception as e:  # noqa: BLE001 - asked again below
                log.warning("Title screen: unreadable reply for chunk %d-%d: %s",
                            i + 1, i + len(chunk), e)
            left_out += [j for j in chunk if j.job_id not in verdicts]
        return left_out

    if left_out := ask(jobs):
        log.info("Title screen: asking again about %d titles the replies left out", len(left_out))
        ask(left_out)
    if missing := sum(1 for j in jobs if j.job_id not in verdicts):
        log.warning("Title screen: no verdict for %d of %d titles", missing, len(jobs))
    return verdicts


def apply(raw: list[Job], kept: list[Job], seen: dict, config: dict
          ) -> tuple[list[Job], list[Job], dict]:
    """Reconcile the keyword filter's output with title-screen verdicts for
    postings not yet tracked; tracked postings pass through so split_new
    refreshes their records. Returns (kept, rejected, stats); `rejected`
    is what was turned away before scoring this run (screen drops, or the
    keyword rejects when the screen is unavailable, and a few of the titles
    with no chance of a rescue) for the weekly audit.
    """
    screened = load()
    # Target employers (config "target_employers"): the title screen never
    # drops a posting there that passed the keyword filter, and a drop
    # remembered from before does not hold it. The screen sees the title
    # only; at Anthropic it dropped "Data Center Power Generation and
    # Microgrids Engineer" (2026-10-30), a role the owner applied to.
    targets = _targets(config)

    def at_target(j: Job) -> bool:
        # A Workday posting must pass on its title. Its description is there
        # only because the laptop fetched it for a possible rescue, and
        # boilerplate passes most: "Senior Vice President, Legal" at a data
        # center company would skip the screen.
        return company_key(j.company) in targets and (
            j.source != "workday" or not j.description
            or bool(filters.apply_filters([replace(j, description="")], config)))

    # A posting already tracked passed the gate the day it was stored, by
    # keyword or by a rescue, and the screen judges only untracked ones.
    # Tracked postings always reach split_new, which refreshes their
    # records, reopens closed ones, and never scores them again. Only the
    # very same posting counts (by job id or the employer's own id): one that
    # merely shares a tracked title may be a different job, and split_new
    # would put its link on that record.
    tracked = Tracked(seen)

    def record_of(j: Job) -> dict | None:
        if filters.is_excluded(j, config["title_exclusions"]):
            return None
        rec = tracked.same_posting(j)
        # split_new takes a relisting of a role the owner closed as a new
        # opening, so the screen judges it like one.
        return rec if rec and (j.job_id in seen or not rec.get("owner_closed")) else None

    unique_raw = list({j.job_id: j for j in raw}.values())
    records = {j.job_id: rec for j in unique_raw if (rec := record_of(j)) is not None}
    tracked_ids = set(records)
    # A copy of a role the owner hid is neither judged nor passed on.
    hidden_ids = {i for i, rec in records.items() if rec.get("hidden")}
    # A remembered verdict is binding. Skipping these in `candidates` below
    # only stops them being re-judged; until this filter they stayed in the
    # keyword filter's `kept` list and walked into state as new on the next
    # run, so the screen's drop lasted exactly one run. 962 of 5,178 tracked
    # records had arrived that way (680 of them keyword passes the screen
    # had dropped), costing a Sonnet scoring each. It does not bind a
    # tracked posting: a strong Nebius role, wrongly closed, came back under
    # a new location, the screen dropped that copy, and the record could
    # never reopen (Jess-job-board, 2026-12-16).
    held = [j for j in kept if j.job_id in screened
            and j.job_id not in tracked_ids and not at_target(j)]
    held_ids = {j.job_id for j in held}
    kept = [j for j in kept if j.job_id not in held_ids | hidden_ids]
    kept_ids = {j.job_id for j in kept}
    kept += [j for j in unique_raw if j.job_id in tracked_ids - hidden_ids - kept_ids]
    kept_ids |= tracked_ids
    candidates = [j for j in raw
                  if j.job_id not in seen and j.job_id not in screened
                  and j.job_id not in tracked_ids
                  and not filters.is_excluded(j, config["title_exclusions"])]
    # Dedupe by identity: the same req arrives from several sources.
    unseen = list({j.job_id: j for j in candidates}.values())
    # A rescue (keyword-rejected, screen says keep) also needs a leadership
    # or role-type signal in the title. The first live run rescued 467
    # postings on the model's benefit of the doubt and the full scorer
    # banded most of them misfit; a title with neither a domain word nor
    # a scope word is almost always an individual-contributor role. Those
    # are turned away without asking: until 2026-12-15 they were judged
    # too, took over half the run's slots and left a growing backlog.
    signals = [k.lower() for k in config.get("rescue_title_keywords", [])]
    passes = [j for j in unseen if j.job_id in kept_ids]
    rescuable = [j for j in unseen if j.job_id not in kept_ids
                 and any(s in j.title.lower() for s in signals)]
    asked = {j.job_id for j in passes + rescuable}
    passed_over = [j for j in unseen if j.job_id not in asked]
    # Keyword passes first: one left out of a full run is scored unscreened.
    unseen = [j for j in passes if not at_target(j)] + rescuable
    if len(unseen) > MAX_JUDGED_PER_RUN:
        log.info("Title screen: %d unseen titles, judging %d this run",
                 len(unseen), MAX_JUDGED_PER_RUN)
        unseen = unseen[:MAX_JUDGED_PER_RUN]
    verdicts = judge(unseen)
    stats = {"screened": len(verdicts), "rescued": 0, "dropped": 0,
             "held": len(held), "available": bool(verdicts) or not unseen}
    # A few for the weekly audit; all of them would crowd out the drops.
    passed_over = random.sample(passed_over, min(AUDIT_PASSED_OVER, len(passed_over)))
    if not unseen:
        log.info("Title screen: nothing to judge, %d held out by a remembered verdict",
                 stats["held"])
        return kept, passed_over, stats
    if not verdicts:
        # A remembered drop still stands when the screen is unavailable.
        log.info("Title screen unavailable: %d held out by a remembered verdict",
                 stats["held"])
        rejected = passed_over + [j for j in unseen if j.job_id not in kept_ids]
        return kept, rejected, stats

    drop_ids, rescued = set(), []
    for j in unseen:
        keep = verdicts.get(j.job_id)
        if keep is None:
            continue  # no verdict: keyword decision stands
        if keep and j.job_id not in kept_ids:
            j.priority = filters.is_priority(j, config["priority_topics"])
            rescued.append(j)
            kept_ids.add(j.job_id)
        elif not keep:
            drop_ids.add(j.job_id)
            screened[j.job_id] = _mark(j)
    stats["rescued"] = len(rescued)
    stats["dropped"] = sum(1 for j in kept if j.job_id in drop_ids)
    kept = [j for j in kept if j.job_id not in drop_ids] + rescued
    rejected = passed_over + [j for j in unseen if j.job_id in drop_ids]
    save(screened)
    log.info("Title screen: %d judged, %d rescued past the keyword filter, "
             "%d keyword passes dropped, %d held out by a remembered verdict",
             stats["screened"], stats["rescued"], stats["dropped"], stats["held"])
    return kept, rejected, stats
