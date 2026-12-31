"""Seen-postings state: dedupe across runs, committed to the repo as JSON."""
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Job
from .util import (AGGREGATOR_SOURCES, Opening, group_key, legacy_text_mode, posting_key,
                   twin_key)

log = logging.getLogger(__name__)

STATE_FILE = Path("state/seen_jobs.json")
DIGEST_FILE = Path("state/digest.json")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


def last_digest() -> str:
    """When the last digest went out (UTC ISO), or "" if none recorded."""
    return _digest_file().get("last_posted_at", "")


def _digest_file() -> dict:
    try:
        return json.loads(DIGEST_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _write_digest(new: dict, keep: tuple[str, ...]) -> None:
    kept = {k: v for k, v in _digest_file().items() if k in keep and v}
    DIGEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    DIGEST_FILE.write_text(json.dumps({**kept, **new}) + "\n")


# What the weekly sections need, whichever digest is written in between.
_WEEKLY = ("weekly", "weekly_at", "held")


def mark_digest(at: str) -> None:
    _write_digest({"last_posted_at": at}, _WEEKLY)


def last_weekly() -> str:
    """The ISO week whose digest carried the weekly sections, or ""."""
    return _digest_file().get("weekly", "")


def last_weekly_at() -> str:
    """When the last separate weekly report went out (UTC ISO), or ""."""
    return _digest_file().get("weekly_at", "")


def mark_weekly(week: str, at: str = "") -> None:
    """`at` is set when the weekly sections went out as a report of their
    own (config "digest_brief"), which also reported what was held for it."""
    if at:
        _write_digest({"weekly": week, "weekly_at": at}, ("last_posted_at", "outage_posted_at"))
    else:
        _write_digest({"weekly": week}, ("last_posted_at", "outage_posted_at", *_WEEKLY))


def hold(**found: list[dict]) -> dict[str, list[dict]]:
    """Add this run's one-time findings (new careers pages and the like) to
    those waiting for the weekly report, and return all that wait."""
    held = _digest_file().get("held") or {}
    held = {k: held.get(k, []) + [r for r in rows if r not in held.get(k, [])]
            for k, rows in found.items()}
    if any(found.values()):
        _write_digest({"held": held}, ("last_posted_at", "outage_posted_at", *_WEEKLY))
    return held


def last_outage() -> str:
    """When the last outage-only digest went out since the last full one."""
    return _digest_file().get("outage_posted_at", "")


def mark_outage(at: str) -> None:
    """Kept apart from the digest's own time: an outage mail must not make
    the day's next run hold back the roles it finds."""
    _write_digest({"last_posted_at": last_digest(), "outage_posted_at": at}, _WEEKLY)


def prune(state: dict, retention_days: int) -> dict:
    """Drop records closed (or, lacking a date, first seen) before the
    cutoff. Open postings stay however old: dropping one would bring it
    back as new and lose the owner's verdicts on it."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    return {k: v for k, v in state.items()
            if v.get("active", True)
            or str(v.get("closed") or v.get("first_seen", "9999"))[:10] >= cutoff}


# Closed by the owner or a filter rather than by the market. None of these
# may be revived by a fetch or a re-score; lowscore alone may be, when a
# later score or the owner's verdict lifts it.
SUPPRESSED = ("owner_closed", "hidden", "excluded", "duplicate")


def suppressed(rec: dict) -> bool:
    return any(rec.get(k) for k in SUPPRESSED)


# Sources that are an employer's own job search, each with a liveness probe.
FRONT_ENDS = ("eightfold", "paradox", "phenom", "oracle", "icims", "avature")


def _market_closed(rec: dict) -> bool:
    """Closed because the posting went away, not by the owner or a filter."""
    return not rec.get("active", True) and not rec.get("lowscore") and not suppressed(rec)


_WORKDAY_SITE = re.compile(r"^https://([^/]+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/job/")


def _workday_site(url: str) -> tuple[str, str] | None:
    """(host, site) of a Workday posting link, lower-cased, or None."""
    m = _WORKDAY_SITE.match(url or "")
    return (m.group(1).lower(), m.group(2).lower()) if m else None


def _may_reopen(rec: dict, job: Job) -> bool:
    """A posting closed on an earlier day that an employer's own board lists
    again is open. Never on an aggregator's word: Indeed keeps listing
    postings whose apply page expiry found gone, and reopening those would
    close them again every next run. Records closed today keep this run's
    closure."""
    from .expiry import ATS_PROVIDERS  # noqa: PLC0415 - expiry imports sources
    # Only full-list boards, whose closure means "missing from a clean
    # fetch": a search-and-probe source (Google, Workday, Microsoft) can
    # list a posting its own probe found gone, and would flap daily.
    # An employer's own search site (FRONT_ENDS) may reopen a record once:
    # the record takes that site's link, so the site's own probe judges it
    # from then on, and a site that lists what its probe finds gone cannot
    # flap it more than that.
    # A Workday posting listed on a different site of the same tenant than
    # the record's link (Flex's Axiom roles left Careers for AXIOM_Careers,
    # 2026-12-14) may reopen it once too, on the same terms: the record
    # takes the new site's link and that site's probe judges it from then.
    moved = (job.source == "workday" and rec.get("source") == "workday"
             and bool(_workday_site(job.url)) and bool(_workday_site(rec.get("url", "")))
             and _workday_site(job.url) != _workday_site(rec.get("url", "")))
    # A record given back its own link (scripts/separate_openings.py) was
    # closed on the word of another opening's page, so its own employer may
    # reopen it once.
    relinked = (rec.get("relinked") and job.source not in AGGREGATOR_SOURCES
                and posting_key(job.url) == posting_key(rec.get("url", "")))
    # A Workday record whose posting the Workday search lists again may
    # reopen once too, unless the cache found that page gone: 41 closed
    # records were listed on 2026-12-17, 21 of them posted again since the
    # closure. The search rarely lists a posting the cache finds gone (1 of
    # 2,651 that day), and the record's own probe judges it from then on.
    from .sources.workday import cached_alive  # noqa: PLC0415
    relisted = (job.source == "workday" and rec.get("source") == "workday"
                and posting_key(job.url) is not None
                and posting_key(job.url) == posting_key(rec.get("url", ""))
                and cached_alive(job.url) is not False)
    trusted = job.source in ATS_PROVIDERS or relinked or (
        (job.source in FRONT_ENDS or moved or relisted) and not rec.get("reopened"))
    return bool(_market_closed(rec) and str(rec.get("closed", ""))[:10] < _today() and trusted)


def _reopen(rec: dict, job: Job) -> bool:
    if not _may_reopen(rec, job):
        return False
    rec["active"] = True
    rec.pop("closed", None)
    rec.pop("relinked", None)
    rec["reopened"] = _today()
    # The listing that proved it open is the one to link to and check next.
    rec.update(url=job.url, source=job.source)
    rec["reopened_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log.info("State: reopened %s @ %s", rec.get("title"), rec.get("company"))
    return True


def unscored_active(state: dict, exclude_ids: set[str]) -> list[str]:
    """Job_ids of active records that never received a score — the residue
    of failed triage chunks. Rescored alongside new jobs each run."""
    return [job_id for job_id, rec in state.items()
            if rec.get("active", True) and "score" not in rec
            and job_id not in exclude_ids]


RESCORE_PER_RUN = 60


def may_rescore(rec: dict) -> bool:
    """Open or archived low, and neither the owner's verdict nor a closed,
    hidden or applied role."""
    return bool((rec.get("active", True) or rec.get("lowscore"))
                and not suppressed(rec) and not rec.get("applied")
                and not (rec.get("scoring_fingerprint") or {}).get("owner"))


def rescore_due(state: dict, exclude_ids: set[str], description_for) -> list[str]:
    """Job_ids of records flagged `rescore` whose description this run can
    read, best band first, at most RESCORE_PER_RUN. Archived low scores
    count: a title alone can bury a good role. Never the owner's verdicts."""
    due = [job_id for job_id, rec in state.items()
           if rec.get("rescore") and job_id not in exclude_ids and may_rescore(rec)
           and description_for(job_id)]
    due.sort(key=lambda job_id: -(state[job_id].get("score") or 0))
    return due[:RESCORE_PER_RUN]


def note_scored(rec: dict, read_description: bool) -> None:
    """After a scoring. One made from the title alone (the site refused the
    description, or had none) is made again, once, when a run reads it."""
    if read_description:
        rec.pop("rescore", None)
    else:
        rec["rescore"] = "scored without its description"


def announce_raised(state: dict, old_bands: dict[str, str]) -> None:
    """Put re-scored records that became good fits in the next digest: they
    were first seen in an earlier one's window. Call after the pay cap,
    which can take the new band away again."""
    good = ("top", "strong")
    for job_id, old in old_bands.items():
        rec = state.get(job_id)
        if rec and rec.get("active", True) and rec.get("band") in good and old not in good:
            rec["digest_unrated"] = True


def has_range(pay: str) -> bool:
    """'$120,000–$150,000', '$120K-$150K', '$45/hr - $60/hr', '$1 to $2'."""
    return bool(re.search(r"\d\s?[kK]?\s?(?:/\s?\w+\s?)?(?:[-–—]|to)\s?\$?\s?\d", pay or ""))


def _better_pay(field: str, new: str, old: str) -> bool:
    """A range replaces a single figure stored earlier ("$126,000" before
    the minimum/maximum format was read)."""
    return field == "pay" and has_range(new) and not has_range(old)


# Fields a later fetch may fill in or improve on a stored record: filled
# when empty, and pay upgraded from a single figure to a range. Never
# replaced otherwise, so copies of one posting (metros, sources) cannot
# flip the stored value run to run.
MERGE_FIELDS = ("date_posted", "pay", "work_mode", "apply_url", "requisition")


def _merge_fields(rec: dict, job: Job) -> bool:
    changed = False
    for field in MERGE_FIELDS:
        value = getattr(job, field)
        if value and (not rec.get(field) or _better_pay(field, value, rec[field])):
            rec[field] = value
            changed = True
    return changed


def _adopt_link(rec: dict, job: Job, listed: dict[str, tuple | None]) -> None:
    """Take the posting's link where it is the better one. `listed` is this
    run's {link: posting key}."""
    # Aggregator copies expire independently of the employer's own posting
    # (an Indeed listing went dead while the role was still open on the
    # company board), so when a direct source matches an aggregator record,
    # adopt its link.
    if rec.get("source") in AGGREGATOR_SOURCES and job.source not in AGGREGATOR_SOURCES:
        rec.update(url=job.url, source=job.source)
    elif job.source == rec.get("source") and job.url:
        # The fetcher is authoritative for its own postings, so link
        # improvements reach records stored earlier. Another city's copy of
        # the opening lends its link only once the record's own is no longer
        # listed.
        held = posting_key(rec.get("url", ""))
        if rec.get("url") not in listed and (
                held in (None, posting_key(job.url)) or held not in listed.values()):
            rec["url"] = job.url


def _add_place(rec: dict, job: Job) -> None:
    """Record an extra metro on the surviving row instead of alerting the
    same opening again."""
    places = rec.setdefault("locations", [rec.get("location", "")])
    if job.location and job.location not in places:
        places.append(job.location)


class Tracked:
    """The record each posting belongs to, if one is tracked. The title
    screen and split_new both ask here: when they disagreed, the screen held
    back postings whose closed record they would have reopened."""

    def __init__(self, state: dict):
        self.state = state
        self.twins, self.groups, self.by_key, self.openings = {}, {}, {}, {}
        # Title and city of this run's postings that carry an employer's id:
        # a record without one there is left for them (split_new).
        self.reserved: set[tuple] = set()
        # Active records last, so a key shared with an old closed copy maps to
        # the open one: matching the closed one would reopen a duplicate.
        for r in sorted(state.values(), key=lambda r: bool(r.get("active", True))):
            self.add(r)

    def add(self, rec: dict) -> None:
        company, title = rec.get("company", ""), rec.get("title", "")
        # Cross-source twins: same company+title+city under a different
        # location string (Indeed "Herndon, VA" vs Amazon "Herndon, Virginia,
        # USA") is the same posting.
        self.twins.setdefault(twin_key(company, title, rec.get("location", "")), []).append(rec)
        self.groups.setdefault(group_key(company, title), []).append(rec)
        # Identity by the ATS's own id survives title renames, which otherwise
        # look like "old posting closed, new posting appeared".
        self.learn(rec)

    def learn(self, rec: dict) -> None:
        """Take in the record's ids, again after it gained one."""
        self.openings[id(rec)] = opening = Opening.of(rec)
        for key in opening.keys:
            self.by_key[key] = rec

    def same_posting(self, job: Job, opening: Opening | None = None) -> dict | None:
        """By the employer's own ids, or by job id unless they rule it out."""
        opening = opening or Opening.of(job)
        for key in opening.keys:
            if key in self.by_key:
                return self.by_key[key]
        rec = self.state.get(job.job_id)
        if rec is None or self.differs(rec, opening) or self.buried(rec, job, opening):
            return None
        return rec

    def buried(self, rec: dict, job: Job, opening: Opening) -> bool:
        """A closed record this posting cannot reopen, though only its words
        tie them: a live posting at the employer would stay hidden behind it."""
        return bool(opening.own_ids and job.source not in AGGREGATOR_SOURCES and _market_closed(rec)
                    and str(rec.get("closed", ""))[:10] < _today() and not _may_reopen(rec, job))

    def differs(self, rec: dict, opening: Opening) -> bool:
        """Whether the employer's ids say the record is another opening."""
        known = self.openings.get(id(rec)) or Opening.of(rec)
        return known.differs(opening)

    def alike(self, job: Job, opening: Opening) -> dict | None:
        """A record of the same title at the same company, city first:
        one the employer's ids do not say is another opening."""
        for index, key in ((self.twins, twin_key(job.company, job.title, job.location)),
                           (self.groups, group_key(job.company, job.title))):
            for rec in reversed(index.get(key, [])):
                if self.differs(rec, opening) or self.buried(rec, job, opening):
                    continue
                if index is self.groups and opening.own_ids and not self.openings[id(rec)].own_ids and twin_key(
                        rec.get("company", ""), rec.get("title", ""), rec.get("location", "")) in self.reserved:
                    continue
                return rec
        return None

    def find(self, job: Job) -> dict | None:
        """The same posting, else the same title at the same company."""
        opening = Opening.of(job)
        return self.same_posting(job, opening) or self.alike(job, opening)


def assign_keys(jobs: list[Job], state: dict) -> None:
    """Give a posting a state key of its own when company, title and
    location are those of another opening, told apart by the employer's ids.
    Run before anything looks a job_id up. Which of two new openings keeps
    the plain key does not matter: the ids find their records later."""
    tracked = Tracked(state)
    key_of = {id(rec): key for key, rec in state.items()}
    openings = [(job, Opening.of(job)) for job in jobs]
    for job, opening in openings:
        job.key = ""
        # Records from before requisitions were stored learn theirs from
        # their own posting, so another city's copy is known for one.
        if job.requisition:
            rec = next((tracked.by_key[k] for k in opening.keys if k in tracked.by_key), None)
            if rec is not None and not rec.get("requisition"):
                rec["requisition"] = job.requisition
                tracked.learn(rec)
    holders: dict[str, list[Opening]] = {}
    for job, opening in openings:
        rec, same = state.get(job.title_id), tracked.same_posting(job, opening)
        if rec is None:
            held = holders.setdefault(job.title_id, [])
            if any(o.differs(opening) for o in held):
                job.key = _own_key(job, opening)
            else:
                held.append(opening)
        elif same is None:
            job.key = _own_key(job, opening)
        elif same is not rec:
            job.key = key_of[id(same)]


def _own_key(job: Job, opening: Opening) -> str:
    own = min(opening.reqs or opening.own_ids)
    return hashlib.sha1("|".join((job.title_id, *own)).encode()).hexdigest()[:16]


def split_new(jobs: list[Job], state: dict, merged: dict[str, str] | None = None) -> list[Job]:
    """Return only jobs not already in state, and record them in state.
    `merged`, when given, is filled with the state key of the record each
    other job was merged into, by job id.

    State stores metadata (not descriptions) so the dashboard can render
    history without bloating the file.
    """
    # A copy of a tracked posting is never re-alerted, but does lend its
    # record missing fields.
    tracked = Tracked(state)
    new = []
    updated = 0
    into: dict[str, int] = {}

    # Of two openings with one title, the one in a record's own city claims
    # a record that names no employer id.
    tracked.reserved = {twin_key(j.company, j.title, j.location) for j in jobs
                        if j.source not in AGGREGATOR_SOURCES and Opening.of(j).own_ids}
    listed = {j.url: posting_key(j.url) for j in jobs}
    for job in jobs:
        opening = Opening.of(job)
        same = tracked.same_posting(job, opening)
        if same is None and job.job_id in state:
            job.key = _own_key(job, opening)   # another opening has the plain one
        if (same is not None and same.get("title") != job.title
                and (same.get("source") in (job.source, *AGGREGATOR_SOURCES)
                     if job.source not in AGGREGATOR_SOURCES
                     else posting_key(job.url) == posting_key(same.get("url", "")))):
            # Same ATS id, new title: the employer renamed the role. Not on
            # the word of another site, whose wording may differ.
            same["title"] = job.title
        if same is None or same is not state.get(job.job_id):
            twin = same or tracked.alike(job, opening)
            if twin is not None and twin.get("owner_closed"):
                # The owner closed that one; a relisting is a new opening.
                twin = None
            if twin is not None:
                into[job.job_id] = id(twin)
                updated += _reopen(twin, job)
                _adopt_link(twin, job, listed)
                _add_place(twin, job)
                updated += _merge_fields(twin, job)
                tracked.learn(twin)
                continue
        else:
            rec = same
            into[job.job_id] = id(rec)
            updated += _reopen(rec, job)
            # This posting's own apply link is current, and marked as its
            # own: expiry may close the record when that page is gone, but
            # never on a link borrowed from a twin (fill-only above).
            if job.apply_url and (rec.get("apply_url") != job.apply_url
                                  or not rec.get("apply_url_own")):
                rec.update(apply_url=job.apply_url, apply_url_own=True)
                updated += 1
            # A work mode the posting's own source read from it is recomputed
            # each time that source sees the posting again (the text rules
            # tightened on 2026-10-23). The scorer's reading is kept, and so
            # is a tag reading (scripts/recheck_indeed_work_mode.py) unless
            # the source now gives a mode. A record from before
            # work_mode_by counts as the source's only when the old rules
            # explain its mode; otherwise it was the scorer's.
            if job.source == rec.get("source"):
                by = rec.get("work_mode_by")
                old = rec.get("work_mode", "")
                if by is None and old:
                    by = "fetch" if legacy_text_mode(old, job.description) else "triage"
                    rec["work_mode_by"] = by
                # Eightfold refuses descriptions on some days; that says
                # nothing about a mode read from one.
                refused = job.source == "eightfold" and not (job.work_mode or job.description)
                if old != job.work_mode and not refused and (by in (None, "", "fetch")
                                             or (by == "tag" and job.work_mode)):
                    rec.update(work_mode=job.work_mode,
                               work_mode_by="fetch" if job.work_mode else "")
                    updated += 1
            _adopt_link(rec, job, listed)   # after the mode, which compares sources
            _add_place(rec, job)
            # Backfill fields added after this record was first stored.
            updated += _merge_fields(rec, job)
            tracked.learn(rec)
            continue
        state[job.job_id] = {
            "title": job.title,
            "company": job.company,
            "location": job.location,
            "url": job.url,
            "source": job.source,
            "priority": job.priority,
            "first_seen": _today(),
            "first_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "date_posted": job.date_posted,
            "pay": job.pay,
            "work_mode": job.work_mode,
            "work_mode_by": "fetch" if job.work_mode else "",
            "apply_url": job.apply_url,
            "apply_url_own": bool(job.apply_url),
            "locations": [job.location],
            **({"requisition": job.requisition} if job.requisition else {}),
        }
        tracked.add(state[job.job_id])
        new.append(job)
    if merged is not None:
        keys = {id(rec): key for key, rec in state.items()}
        merged.update({jid: keys[rec] for jid, rec in into.items() if rec in keys})
    if updated:
        log.info("State: filled or improved fields on %d tracked record(s)", updated)
    return new
