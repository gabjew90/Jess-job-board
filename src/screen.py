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
target employer (see `apply`). Each drop records the prompt, profile and
model it was given under (`verdict_version`); after any of them changes, a
drop is stale and up to `screen_rejudge_per_run` stale drops a run are
judged again. Without the claude CLI (local runs), the
keyword filter's decision stands unchanged.

Only titles whose verdict can change something are judged: a keyword
reject with no `rescue_title_keywords` signal is never rescued, and a
keyword pass at a target employer is never dropped.
"""
import hashlib
import json
import logging
import os
import random
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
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
# Protected titles the keyword filter rejected that go to the scorer
# unjudged in one run (target employers first); the rest wait for the next
# run, and one never remembered as a drop is judged meanwhile. History
# (Nov 22 to Dec 18) had 28 such titles among 11,294 drops, and 12 of
# 2,656 Workday postings: this bounds a bad day, not a normal one.
MAX_PROMOTED_PER_RUN = 25
# Stale remembered drops judged again per run (config
# "screen_rejudge_per_run"): about one more screen call a run, so a prompt
# or profile change reaches the ~1,300 held titles over a week or two.
REJUDGE_PER_RUN = 120
_SENIOR = re.compile(r"\b(chief|director|head|vp|svp|evp|vice president|general manager|president)\b", re.I)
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


# Appended to PROMPT when config "tier1_permissive" is on. Tier 1 is the
# owner's short list of employers where a miss costs most (config
# "tier1_employers"); there the screen keeps on doubt.
TIER1_NOTE = """

Postings whose line ends in "| TIER 1" are at employers the candidate
prioritizes above all others. For those, DROP only a clear misfit under
STEP 3 (trades, technicians, junior or entry-level roles, and functions
unrelated to the candidate's work such as HR, legal, accounting or
software engineering unrelated to energy or infrastructure). When in any
doubt, KEEP: the next pass reads the description."""
# Tier 1 keyword rejects with a leadership or role-type title sent to the
# scorer unjudged per run (config "tier1_promoted_per_run").
TIER1_PROMOTED_PER_RUN = 25
_tier1_ids: set[str] = set()   # postings judge() marks as Tier 1 this run
# How each posting went through `apply`, by job id, for the run archive (the
# path names are listed in src/run_archive.py).
DECISIONS: dict[str, str] = {}


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def verdict_version(config: dict) -> str:
    """The screening regime a verdict was given under: the prompt, the
    profile it embeds and the model. A remembered drop from another regime
    is stale. It stays binding, but up to `screen_rejudge_per_run` stale
    drops a run are judged again (see `apply`), so a profile or prompt
    change reaches old verdicts gradually instead of never (NVIDIA's "DSX
    Energy Engineer", dropped 2026-11-03, stayed hidden 47 days under
    prompts that had since changed) and never all at once."""
    profile = triage.PROFILE.read_text() if triage.PROFILE.exists() else ""
    parts = [PROMPT, profile, SCREEN_MODEL]
    if tier1_permissive(config):
        parts += [TIER1_NOTE, ",".join(sorted(_tier1(config)))]
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()[:8]


def _mark(j: Job, version: str) -> str:
    """A remembered verdict: the date first, so retention still compares
    it as a date, then the regime it was given under, then the title and
    company, so a drop can be audited."""
    return f"{_today()} | v:{version} | {j.title[:90]} @ {j.company[:40]}"


def current(mark, version: str) -> bool:
    """Whether a remembered verdict was given under this regime. Marks
    from before versioning (a bare date, or date | title) are stale."""
    return isinstance(mark, str) and f" | v:{version} | " in mark


def _targets(config: dict) -> set[str]:
    return {company_key(c) for c in config.get("target_employers", [])}


def tier1_permissive(config: dict) -> bool:
    return bool(config.get("tier1_permissive"))


def _tier1(config: dict) -> set[str]:
    """Tier 1 employers (config "tier1_employers"), or none while
    "tier1_permissive" is off."""
    if not tier1_permissive(config):
        return set()
    return {company_key(c) for c in config.get("tier1_employers", [])}


def _monitored(config: dict) -> set[str]:
    """Every employer the board watches by name: target employers, the
    Indeed company watch, and every board and careers site in config."""
    names = list(config.get("target_employers", [])) + list(config.get("indeed_company_watch", []))
    for kind in ("ats_boards", "workday_boards", "successfactors_boards", "career_sites"):
        names += [e.get("company", "") for e in config.get(kind, [])]
    return {company_key(n) for n in names if n}


@lru_cache(maxsize=16)
def _pattern(text: str) -> re.Pattern:
    # A bad pattern in config fails the run loudly.
    return re.compile(text, re.I)


def described(j: Job, config: dict) -> bool:
    """config "description_protected": {employer: pattern}. A posting at
    that employer whose description matches is scored rather than judged on
    its title. NVIDIA names energy-strategy roles "Engineer": the screen
    dropped "DSX Energy Engineer" (2026-11-03) and "DSX Delivery Energy
    Engineer" (2026-12-18), and both banded top once scored (2026-12-20).
    Off when unset, and for a posting without a description. Not for
    Workday postings: their descriptions are fetched only for a possible
    rescue, and boilerplate matches (see at_target in apply). NVIDIA's own
    careers site (Eightfold) lists the same roles with their descriptions.
    A keyword reject that matches goes to the scorer like a protected title,
    within MAX_PROMOTED_PER_RUN."""
    rules = config.get("description_protected") or {}
    if not rules or not j.description or j.source == "workday":
        return False
    key = company_key(j.company)
    return any(company_key(name) == key and _pattern(text).search(j.description)
               for name, text in rules.items())


def protected(j: Job, config: dict, monitored: set[str] | None = None) -> bool:
    """A leadership title (filters.leadership_title: product line, product
    portfolio, product-management leadership, commercialization, business
    unit) at a monitored employer. The screen never decides these on the
    title: it dropped "Global Product Line Manager - Modular" at Axiom
    (2026-12-15) while the same title for AI Pods banded top, and Eaton's
    "3 Phase UPS Product Line Manager" (2026-12-12). The scorer reads the
    description instead."""
    if monitored is None:
        monitored = _monitored(config)
    return filters.leadership_title(j.title, config) and company_key(j.company) in monitored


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
                + (" | TIER 1" if j.job_id in _tier1_ids else "")
                for n, j in enumerate(chunk, 1))
            prompt = PROMPT + (TIER1_NOTE if _tier1_ids else "")
            try:
                raw = triage._run_claude(prompt.format(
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
    version = verdict_version(config)
    # Target employers (config "target_employers"): the title screen never
    # drops a posting there that passed the keyword filter, and a drop
    # remembered from before does not hold it. The screen sees the title
    # only; at Anthropic it dropped "Data Center Power Generation and
    # Microgrids Engineer" (2026-10-30), a role the owner applied to.
    targets = _targets(config)
    tier1 = _tier1(config)
    monitored = _monitored(config)
    new_terms = bool(config.get("title_terms") or config.get("description_terms"))
    plain = {**config, "title_terms": [], "description_terms": []}

    def shielded(j: Job) -> bool:
        return (at_target(j) or at_target(j, tier1) or protected(j, config, monitored)
                or described(j, config))

    def at_target(j: Job, keys: set[str] = targets) -> bool:
        # Tier 1 (config "tier1_permissive"), when on, is shielded alike.
        # A Workday posting must pass on its title. Its description is there
        # only because the laptop fetched it for a possible rescue, and
        # boilerplate passes most: "Senior Vice President, Legal" at a data
        # center company would skip the screen.
        # A pass owed only to the whole-word term lists (title_terms,
        # description_terms) skips the screen only with a leadership or
        # senior title: "Chief Engineer, MV Switchgear" at Fluidstack, not
        # "Manufacturing Engineer, Inverter Soldering" at Tesla or "Principal
        # Applied Scientist, Transformer Models" at Microsoft.
        if company_key(j.company) not in keys:
            return False
        if j.source != "workday" and not new_terms:
            return True   # a board without the term lists: as before
        probe = replace(j, description="") if j.source == "workday" and j.description else j
        if filters.apply_filters([probe], plain):
            return True
        return ((filters.leadership_title(j.title, config) or bool(_SENIOR.search(j.title)))
                and bool(filters.apply_filters([probe], config)))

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
            and j.job_id not in tracked_ids and not shielded(j)]
    held_ids = {j.job_id for j in held}
    DECISIONS.clear()
    DECISIONS.update(dict.fromkeys(held_ids, "remembered_drop"))
    DECISIONS.update(dict.fromkeys(hidden_ids, "hidden"))
    kept = [j for j in kept if j.job_id not in held_ids | hidden_ids]
    kept_ids = {j.job_id for j in kept}
    kept += [j for j in unique_raw if j.job_id in tracked_ids - hidden_ids - kept_ids]
    kept_ids |= tracked_ids
    candidates = [j for j in raw
                  if j.job_id not in seen and j.job_id not in screened
                  and j.job_id not in tracked_ids
                  and not filters.is_excluded(j, config["title_exclusions"])]
    # A protected leadership title, or a described posting, that the keyword
    # filter rejected goes to the scorer unjudged, a remembered drop
    # included, so its description is read rather than its title guessed at.
    promoted = list({j.job_id: j for j in raw
                     if j.job_id not in seen and j.job_id not in tracked_ids
                     and j.job_id not in kept_ids
                     and (protected(j, config, monitored) or described(j, config))
                     and not filters.is_excluded(j, config["title_exclusions"])}.values())
    promoted.sort(key=lambda j: company_key(j.company) not in targets)
    promoted = promoted[:MAX_PROMOTED_PER_RUN]
    # Tier 1, when on: a keyword reject with a leadership or role-type
    # title goes to the scorer unjudged, a remembered drop included.
    promoted_ids = {j.job_id for j in promoted}
    tier1_promoted = list({j.job_id: j for j in raw
                           if company_key(j.company) in tier1 and j.job_id not in seen
                           and j.job_id not in tracked_ids and j.job_id not in kept_ids
                           and j.job_id not in promoted_ids
                           and filters.rescue_signal(j.title, config)
                           and not filters.is_excluded(j, config["title_exclusions"])}.values())
    tier1_promoted = tier1_promoted[:int(config.get("tier1_promoted_per_run", TIER1_PROMOTED_PER_RUN))]
    # Untracked keyword passes, until the screen judges them.
    for j in kept:
        if j.job_id not in tracked_ids:
            DECISIONS[j.job_id] = (
                "unjudged" if not shielded(j) else
                "shielded" if at_target(j) or protected(j, config, monitored) or described(j, config)
                else "tier1_shielded")
    DECISIONS.update(dict.fromkeys(tracked_ids - hidden_ids, "tracked"))
    DECISIONS.update(dict.fromkeys((j.job_id for j in promoted), "promoted"))
    DECISIONS.update(dict.fromkeys((j.job_id for j in tier1_promoted), "tier1_promoted"))
    promoted += tier1_promoted
    for j in promoted:
        j.priority = filters.is_priority(j, config["priority_topics"])
    kept += promoted
    kept_ids |= {j.job_id for j in promoted}
    promoted_ids = {j.job_id for j in promoted}
    candidates = [j for j in candidates if j.job_id not in promoted_ids]
    # Every other posting a remembered drop holds out, keyword pass or not.
    for j in raw:
        if j.job_id in screened and j.job_id not in kept_ids | tracked_ids and j.job_id not in seen:
            DECISIONS.setdefault(j.job_id, "remembered_drop")
    # Dedupe by identity: the same req arrives from several sources.
    unseen = list({j.job_id: j for j in candidates}.values())
    # A rescue (keyword-rejected, screen says keep) also needs a leadership
    # or role-type signal in the title. The first live run rescued 467
    # postings on the model's benefit of the doubt and the full scorer
    # banded most of them misfit; a title with neither a domain word nor
    # a scope word is almost always an individual-contributor role. Those
    # are turned away without asking: until 2026-12-15 they were judged
    # too, took over half the run's slots and left a growing backlog.
    passes = [j for j in unseen if j.job_id in kept_ids]
    rescuable = [j for j in unseen if j.job_id not in kept_ids
                 and filters.rescue_signal(j.title, config)]
    # Tier 1, when on: every other keyword reject is judged too, leniently
    # (TIER1_NOTE), after the rest.
    tier1_rest = [j for j in unseen if j.job_id not in kept_ids
                  and company_key(j.company) in tier1
                  and not filters.rescue_signal(j.title, config)]
    rescuable += tier1_rest
    _tier1_ids.clear()
    _tier1_ids.update(j.job_id for j in unique_raw if company_key(j.company) in tier1)
    asked = {j.job_id for j in passes + rescuable}
    passed_over = [j for j in unseen if j.job_id not in asked]
    DECISIONS.update(dict.fromkeys((j.job_id for j in passed_over), "passed_over"))
    # Stale remembered drops (another prompt, profile or model) the screen
    # could reverse, judged again a few at a time: keyword passes it holds
    # out, and keyword rejects with a rescue signal. Target and Tier 1 employers
    # first.
    stale = list({j.job_id: j for j in [j for j in held if j.job_id not in kept_ids] + [
        j for j in raw if j.job_id in screened and j.job_id not in seen
        and j.job_id not in tracked_ids and j.job_id not in kept_ids
        and not filters.is_excluded(j, config["title_exclusions"])
        and filters.rescue_signal(j.title, config)]
        if not current(screened.get(j.job_id), version)}.values())
    stale.sort(key=lambda j: company_key(j.company) not in targets | tier1)
    rejudge = stale[:max(0, int(config.get("screen_rejudge_per_run", REJUDGE_PER_RUN)))]
    rejudge_ids = {j.job_id for j in rejudge}
    tier1_rest_ids = {j.job_id for j in tier1_rest}
    # Keyword passes first: one left out of a full run is scored unscreened.
    unseen = [j for j in passes if not shielded(j)] + rejudge + rescuable
    if len(unseen) > MAX_JUDGED_PER_RUN:
        log.info("Title screen: %d unseen titles, judging %d this run",
                 len(unseen), MAX_JUDGED_PER_RUN)
        for j in unseen[MAX_JUDGED_PER_RUN:]:
            if j.job_id not in kept_ids:
                DECISIONS.setdefault(j.job_id, "deferred")   # a remembered drop stays one
        unseen = unseen[:MAX_JUDGED_PER_RUN]
    for j in unseen:   # until a verdict comes back
        if j.job_id not in kept_ids:
            DECISIONS.setdefault(j.job_id, "rescue_unjudged")
    verdicts = judge(unseen)
    stats = {"screened": len(verdicts), "rescued": 0, "dropped": 0,
             "held": len(held), "protected": len(promoted),
             "tier1_promoted": len(tier1_promoted), "tier1_judged": len(tier1_rest),
             "stale": len(stale), "rejudged": sum(1 for i in rejudge_ids if i in verdicts),
             "restored": 0, "available": bool(verdicts) or not unseen}
    if promoted:
        log.info("Title screen: %d leadership titles at watched employers sent to the "
                 "scorer unjudged: %s", len(promoted),
                 "; ".join(f"{j.title[:60]} @ {j.company[:30]}" for j in promoted[:20]))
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
            if j.job_id in rejudge_ids:
                # A stale drop reversed: the posting goes on as if never dropped.
                screened.pop(j.job_id, None)
                stats["restored"] += 1
                DECISIONS[j.job_id] = "restored"
            else:
                DECISIONS[j.job_id] = "tier1_rescued" if j.job_id in tier1_rest_ids else "rescued"
        elif keep:
            DECISIONS[j.job_id] = "passed_screen"
        else:
            drop_ids.add(j.job_id)
            screened[j.job_id] = _mark(j, version)
            DECISIONS[j.job_id] = "dropped_again" if j.job_id in rejudge_ids else "screen_drop"
    stats["rescued"] = len(rescued) - stats["restored"]
    stats["dropped"] = sum(1 for j in kept if j.job_id in drop_ids)
    kept = [j for j in kept if j.job_id not in drop_ids] + rescued
    rejected = passed_over + [j for j in unseen if j.job_id in drop_ids]
    save(screened)
    log.info("Title screen: %d judged, %d rescued past the keyword filter, "
             "%d keyword passes dropped, %d held out by a remembered verdict; "
             "%d of %d stale verdicts judged again, %d reversed",
             stats["screened"], stats["rescued"], stats["dropped"], stats["held"],
             stats["rejudged"], stats["stale"], stats["restored"])
    return kept, rejected, stats
