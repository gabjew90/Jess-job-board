"""Daily pipeline: scrape → filter → dedupe → persist → dashboard → notify."""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import (app_benchmark, dashboard, descriptions, discovery, eval_sample,
               eval_tracks, expiry, feedback, filters, health, metrics, notify, run_archive, screen,
               state as state_mod, triage)
from .models import Job
from .util import Opening, company_key, shared_text, workday_public_url
from .sources import (ats_boards, career_sites, hyperscalers, jobspy_source,
                      successfactors, workday)

log = logging.getLogger(__name__)

LATEST_RUN = Path("data/latest_run.json")
DESCRIPTION_CAP = 2000  # chars kept per job for the triage step


# Hours that must pass before another digest goes out (owner, 2026-11-22:
# one a day). Two runs on the same day sit 1-3 hours apart; consecutive
# days' runs, 18 or more.
DIGEST_GAP_HOURS = 12
# A dry run (owner, 2026-12-19: test a change without waiting for the
# evening run) does everything up to the digest, then writes DRY_REPORT and
# stops: no digest is posted, and the workflow commits nothing. Its scoring
# calls are spent again by the next real run.
DRY_RUN = os.environ.get("JOBWATCH_DRY_RUN") == "1"
# A hand-started run (owner, 2026-12-19) can send its digest inside the gap.
FORCE_DIGEST = os.environ.get("JOBWATCH_FORCE_DIGEST") == "1"
DRY_REPORT = Path("data/dry_run.json")

def relevant_by_source(kept: list[Job], config: dict) -> dict[str, int]:
    """{source-health label: postings that passed the relevance filter}, for
    the employer sites whose searches can be cut (health.missing). Left out:
    Indeed and full-list boards; keep_all employers, whose every posting
    passes; and the hyperscalers, whose counts are per search, not per
    posting."""
    labels: dict[tuple[str, str], str] = {}
    for kind, provider, label in (
            ("workday_boards", lambda e: "workday", workday.board_label),
            ("career_sites", lambda e: e.get("provider"), career_sites.label),
            ("successfactors_boards", lambda e: "successfactors", successfactors.label)):
        for e in config.get(kind, []):
            if e.get("facet_sets") or e.get("keep_all") or not e.get("company") or not provider(e):
                continue
            try:
                labels.setdefault((provider(e), company_key(e["company"])), label(e))
            except KeyError:   # a broken entry fails its own source, not the run
                continue
    counts: dict[str, int] = {}
    for job in kept:
        label = labels.get((job.source, company_key(job.company)))
        if label:
            counts[label] = counts.get(label, 0) + 1
    return counts


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    started = datetime.now(timezone.utc)
    config = json.loads(Path("config.json").read_text())

    raw = (jobspy_source.fetch(config) + hyperscalers.fetch(config)
           + ats_boards.fetch(config) + workday.fetch(config)
           + successfactors.fetch(config) + career_sites.fetch(config))
    log.info("Fetched %d raw postings", len(raw))
    triage.SHARED = shared_text(raw)
    triage.STRETCH = bool(config.get("stretch_roles"))
    health.relevant(relevant_by_source(filters.apply_filters(raw, config), config))
    health.save_run()
    for s in health.summary():
        if s["status"] not in ("ok", "truncated"):   # the UNREAD lines cover those
            log.warning("SOURCE HEALTH %s: %s (last results: %s)",
                        s["source"], s["status"], s["last_results"] or "never")

    kept = filters.apply_filters(raw, config)
    log.info("%d postings after relevance filter/exclusions", len(kept))

    seen = state_mod.load()
    # Links stored before a board's "site_aliases" was set are moved too, so
    # the fix does not wait for Indeed to return the posting again.
    for rec in seen.values():
        if rec.get("apply_url"):
            rec["apply_url"] = workday_public_url(rec["apply_url"], config.get("workday_boards", []))
    # The owner's verdicts come first: the screen and split_new both treat a
    # relisting of a role the owner closed as a new opening.
    fb = feedback.load(config.get("feedback_authors", []))
    feedback.sweep_state(seen, fb["hide"])
    archive_floor = config.get("auto_archive_below", 25)
    feedback.apply_verdicts(seen, fb["verdicts"], archive_floor)
    feedback.apply_log(seen)

    state_mod.assign_keys(raw, seen)

    # Title screen: model judgment on postings not yet tracked — rescues
    # flat titles at target employers past the keyword gate and drops the
    # obvious misfits it let through. Rejects feed the weekly filter audit.
    keyword_ids = {j.job_id for j in kept}
    kept, rejected, screen_stats = screen.apply(raw, kept, seen, config)

    kept = [j for j in kept if not feedback.matches(j, fb["hide"])]
    closed_recs = expiry.sweep(seen, raw, config)
    gate_ids = {id(j): j.job_id for j in raw}   # split_new may re-key a posting
    merged: dict[str, str] = {}
    new_jobs = state_mod.split_new(kept, seen, merged)
    seen = state_mod.prune(seen, config.get("state_retention_days", 180))
    successfactors.backfill_pay(seen, config.get("pay_backfill_per_run", 40))
    log.info("%d NEW postings (%d tracked total)", len(new_jobs), len(seen))

    # Full records (with capped descriptions), for inspection/debugging.
    LATEST_RUN.parent.mkdir(parents=True, exist_ok=True)
    LATEST_RUN.write_text(json.dumps(
        [{**j.to_dict(), "description": j.description[:DESCRIPTION_CAP]} for j in new_jobs],
        indent=1,
    ) + "\n")

    # Rescue records left unscored by previously failed triage chunks:
    # they'd otherwise never be scored again (score() only sees new jobs).
    new_ids = {j.job_id for j in new_jobs}
    # Every posting fetched, its path, outcome and description, for tracing
    # a miss later (uploaded as a 90-day artifact; not committed).
    screen_stats["archive"] = run_archive.write(
        raw, screen.DECISIONS, keyword_ids, {j.job_id for j in kept}, new_ids, config,
        gate_ids, merged, set(screen._tier1_ids))
    desc_by_id = {j.job_id: j.description for j in raw if j.description}
    # A record merged from another source's copy is keyed by that copy's
    # id, so the description this run fetched is also found by the
    # employer's ids, then by company and the exact title (not group_key,
    # whose 40-character title prefix lets two different postings share a
    # description), and never from what the ids say is another opening.
    exact = lambda company, title: (company_key(company), " ".join(title.lower().split()))
    desc_by_key: dict[tuple, str] = {}
    desc_by_title: dict[tuple, list] = {}
    for j in raw:
        if j.description:
            opening = Opening.of(j)
            desc_by_key.update(dict.fromkeys(opening.keys, j.description))
            desc_by_title.setdefault(exact(j.company, j.title), []).append((opening, j.description))

    backfill: dict[str, str] = {}   # fetched for re-scoring (see below)

    def description_for(jid: str) -> str:
        r = seen[jid]
        if text := backfill.get(jid) or desc_by_id.get(jid):
            return text
        opening = Opening.of(r)
        return (next((desc_by_key[k] for k in opening.keys if k in desc_by_key), "")
                or next((text for o, text in desc_by_title.get(exact(r.get("company", ""), r.get("title", "")), ())
                         if not opening.differs(o)), ""))

    def from_record(jid: str) -> Job:
        r = seen[jid]
        # The record's own key: a title renamed in place no longer hashes to it.
        return Job(title=r["title"], company=r["company"], location=r["location"],
                   url=r["url"], source=r["source"], description=description_for(jid), key=jid)

    rescue_jobs = [from_record(jid) for jid in state_mod.unscored_active(seen, new_ids)]
    if rescue_jobs:
        log.warning("Rescuing %d previously unscored records (failed chunks)",
                    len(rescue_jobs))

    # Records flagged for another scoring (state.note_scored).
    flagged_ids = state_mod.rescore_due(seen, new_ids | {j.job_id for j in rescue_jobs}, description_for)
    flagged_jobs = [from_record(jid) for jid in flagged_ids]
    flagged_bands = {jid: seen[jid].get("band") for jid in flagged_ids}
    if flagged_jobs:
        log.info("Re-scoring %d records flagged for it", len(flagged_jobs))

    # One-time re-scoring after a rubric or fetcher change: records scored
    # before `rescore_scored_before` are scored again when they banded in
    # `rescore_bands` (default top and strong), or come from a source in
    # `rescore_sources` (any band, archived
    # low scores included: a source that fed the scorer bad descriptions
    # mis-banded low as well as high). Only when this run fetched the
    # posting's description, or the posting's own source returns it now
    # (descriptions.fetch), so the new band reads the real text; at most
    # `rescore_max_per_run` per run; owner verdicts are never overwritten.
    # Remove the keys when done.
    rescore_jobs = []
    cutoff = config.get("rescore_scored_before")
    if cutoff:
        taken = new_ids | {j.job_id for j in rescue_jobs} | set(flagged_ids)
        sources = set(config.get("rescore_sources", []))
        bands = set(config.get("rescore_bands", ["top", "strong"]))
        unknown = bands - set(triage.BAND_ORDER)
        if unknown:
            log.warning("rescore_bands has unknown band(s) %s; they match nothing", sorted(unknown))

        def wanted(r: dict) -> bool:
            if state_mod.suppressed(r) or r.get("applied"):
                return False
            if r.get("source") in sources:
                return r.get("active", True) or r.get("lowscore")
            return r.get("active", True) and r.get("band") in bands

        due = [jid for jid, r in seen.items()
               if jid not in taken and wanted(r)
               and not (r.get("scoring_fingerprint") or {}).get("owner")
               and ((r.get("scoring_fingerprint") or {}).get("at") or "") < cutoff
               and (description_for(jid) or r.get("source") in descriptions.SOURCES)]
        rank = {b: i for i, b in enumerate(reversed(triage.BAND_ORDER))}   # top first
        due.sort(key=lambda jid: rank.get(seen[jid].get("band"), len(rank)))
        total, cap = len(due), config.get("rescore_max_per_run", 60)
        # Fetch in slices until the cap is filled, so postings whose page
        # cannot be read do not take the slots on every run.
        picked, pos = [], 0
        while len(picked) < cap and pos < min(len(due), 3 * cap):
            batch = due[pos:pos + cap - len(picked)]
            pos += len(batch)
            backfill.update(descriptions.fetch({jid: seen[jid] for jid in batch
                                                if not description_for(jid)}))
            picked += [jid for jid in batch if description_for(jid)]
        rescore_jobs = [from_record(jid) for jid in picked]
        if rescore_jobs:
            log.info("Re-scoring %d of %d records scored before %s",
                     len(rescore_jobs), total, cutoff)

    to_score = new_jobs + rescue_jobs + flagged_jobs + rescore_jobs
    bands_before = {j.job_id: (seen.get(j.job_id) or {}).get("band") for j in to_score}
    scores = triage.score(to_score, fb["text"])
    # A re-score that drops a top, strong or possible record two or more
    # bands is checked once more (triage.confirm_drops).
    again = flagged_jobs + rescore_jobs
    triage.confirm_drops(again, scores,
                         {j.job_id: seen[j.job_id] for j in again}, fb["text"])
    fingerprint = triage.scoring_fingerprint(fb["text"])
    # Clear misfits (score < 25) are auto-archived: they stay in state for
    # dedupe but never occupy the dashboard or future attention.
    for job in to_score:
        s = scores.get(job.job_id)
        if not s:
            continue
        rec = seen.get(job.job_id)
        owner = rec is not None and (rec.get("scoring_fingerprint") or {}).get("owner")
        if rec is not None and not owner:  # an owner's verdict is never overwritten
            rec.update({k: s[k] for k in ("band", "score", "rationale",
                                          "seniority_match")})
            rec.pop("pay_capped", None)
            rec["scoring_fingerprint"] = fingerprint
            state_mod.note_scored(rec, bool(job.description))
            if s["score"] < archive_floor:
                rec["active"] = False
                rec["closed"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                rec["lowscore"] = True
            elif rec.get("lowscore") and not state_mod.suppressed(rec):
                # Re-scored above the floor: an archived low score comes back.
                rec.update(active=True, lowscore=False)
                rec.pop("closed", None)
        # LLM-extracted pay/mode fill gaps only — structured API fields win.
        for field in ("pay", "work_mode"):
            if s.get(field) and not getattr(job, field):
                setattr(job, field, s[field])
                if rec is not None and not rec.get(field):
                    rec[field] = s[field]
                    if field == "work_mode":
                        rec["work_mode_by"] = "triage"
    # Band distribution per run — a static distribution while the input mix
    # moves means the model is regressing to the band center.
    from collections import Counter
    dist = Counter(s["band"] for s in scores.values())
    log.info("Band distribution this run: %s", dict(dist))
    dist_file = Path("state/band_distribution.json")
    hist = json.loads(dist_file.read_text()) if dist_file.exists() else []
    hist.append({"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                 "scored": len(scores), "bands": dict(dist)})
    dist_file.write_text(json.dumps(hist[-120:], indent=1) + "\n")

    floor = config.get("pay_floor", 0)
    capped = sum(triage.pay_cap(r, floor) for r in seen.values()
                 if r.get("active", True) or r.get("pay_capped"))
    if capped:
        log.info("Pay floor $%s: %d records capped at possible", f"{floor:,.0f}", capped)
    state_mod.announce_raised(seen, flagged_bands)
    # Best matches (owner, 2026-11-26): top roles whose title matches config
    # "spotlight" sort first on the board and lead the digest.
    try:
        spot = re.compile(config.get("spotlight") or "(?!)", re.I)
        notify.SPOTLIGHT = spot
    except re.error as e:
        log.warning("config spotlight is not a valid pattern (%s); no best matches", e)
        spot = re.compile("(?!)")
    for r in seen.values():
        # Applied roles have their own section and no pin.
        if (r.get("active", True) and r.get("band") == "top" and not r.get("applied")
                and spot.search(r.get("title") or "")):
            r["spotlight"] = True
        else:
            r.pop("spotlight", None)
    state_mod.save(seen)
    run_archive.add_bands(seen)

    # Learn coverage: companies repeatedly surfacing strong/top roles that we
    # only see via aggregators get their direct board found and wired in, so
    # future postings arrive with canonical links, descriptions and exact
    # expiry instead of an aggregator copy that dies on its own schedule.
    discovered, unresolved = discovery.run(seen, config)
    if discovered:
        cfg_path = Path("config.json")
        cfg = json.loads(cfg_path.read_text())
        for d in discovered:
            cfg.setdefault(d["kind"], []).append(d["entry"])
        # A wired company no longer needs its Indeed watch query.
        cfg["indeed_company_watch"] = [
            c for c in cfg.get("indeed_company_watch", [])
            if not any(discovery.same_org(c, d["company"]) for d in discovered)]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
        config = cfg
        for d in discovered:
            log.info("Wired direct board: %s via %s/%s",
                     d["company"], d["provider"], d["board"])

    dashboard.generate(seen, health.summary(),
                       config.get("dashboard_max_rows", 500),
                       theme=config.get("theme"),
                       title=config.get("board_title", "Job Watcher"))

    if DRY_RUN:
        dry_report(to_score, bands_before, seen, new_ids, screen_stats,
                   health.silent_watch(config, seen))
        return

    # One digest a day (owner, 2026-11-22): runs fire more than once a day,
    # and a rolling 24h window sent the same roles twice. A later run the
    # same day posts nothing; what it found waits for the next digest,
    # which covers everything since the one before. Applied roles never
    # appear. Closures likewise accumulate until a digest reports them.
    # With config "digest_brief" (owner, 2026-12-30; Job-watcher only) the
    # digest holds the matches to act on, and the rest waits for a weekly
    # report of its own.
    brief = bool(config.get("digest_brief"))
    if brief:
        held = state_mod.hold(discovered=discovered, unresolved=unresolved)
        discovered, unresolved = held["discovered"], held["unresolved"]
    archive = run_archive.rows_or_empty()
    digest_sent = False
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    last = state_mod.last_digest()
    window_h = config.get("digest_window_hours", 24)
    since = last or (now - timedelta(hours=window_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # A posting that went out unrated (its scoring chunk failed) comes back
    # once rated, though it was first seen before this window.
    window = [r for r in seen.values()
              if r.get("active", True) and not r.get("applied")
              and ((r["first_seen_at"] > since if r.get("first_seen_at")
                    else r.get("first_seen") == today)
                   or (r.get("digest_unrated") and r.get("band"))
                   # A good fit that reopened: an earlier digest may have
                   # called it closed.
                   or (r.get("reopened_at") and r.get("band") in ("top", "strong")))]
    # Closures go in the digest, or in the weekly report beside brief ones.
    # Before the first report, a week back: "closed_notified" keeps out what
    # an earlier digest already listed.
    told = ((state_mod.last_weekly_at() or (now - timedelta(days=7)).strftime("%Y-%m-%d"))
            if brief else last)
    closed_since = (told[:10] if told else today)
    # Reported per closure date, so a posting that reopens and closes again
    # is reported again.
    closed_list = [r for r in seen.values()
                   if not r.get("active", True)
                   and r.get("closed_notified") != str(r.get("closed", ""))[:10]
                   and not (r.get("lowscore") or (state_mod.suppressed(r) and not r.get("owner_closed")))
                   and str(r.get("closed", ""))[:10] >= closed_since]
    since_dt = datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    hours = max(1, round((now - since_dt).total_seconds() / 3600))

    # Elapsed time, not the calendar day: a digest posted just after UTC
    # midnight (a hand-run in the owner's evening) must not cost the next
    # morning's. The owner's runs on one day sit a few hours apart.
    if last and hours < DIGEST_GAP_HOURS and not FORCE_DIGEST:
        log.info("Last digest %dh ago (%s); %d postings and %d closures wait "
                 "for the next one", hours, last, len(window), len(closed_list))
    elif brief:
        weekly_due = state_mod.last_weekly() != eval_sample.week(now)
        digest_sent = send_brief(config, seen, window, since, hours, now)
        if weekly_due:
            try:
                send_report(config, seen, archive, rejected, screen_stats, closed_list,
                            discovered, unresolved, archive_floor, now)
            except Exception:  # noqa: BLE001 - the digest is out; its marks must be committed
                log.exception("Weekly report not sent; the next run tries again")
    elif window or closed_list or notify.outage_due(
            health.summary(), now, DIGEST_GAP_HOURS):
        # Digest floor never sits below the archive floor.
        digest_floor = max(config.get("digest_min_score", 40), archive_floor)
        # Weekly, with the first digest of each ISO week (Mondays only, a week
        # whose run started after midnight UTC went without): sample archived records for hand-grading — the
        # archive filter's false-negative rate is invisible otherwise.
        # A source failing run after run: the day it becomes chronic, then
        # weekly while it lasts.
        weekly_due = state_mod.last_weekly() != eval_sample.week(now)
        chronic = [c for c in health.chronic(config) if weekly_due or newly_chronic(c, since)]
        weekly = weekly_checks(config, seen, archive, rejected, now) if weekly_due else {}
        log.info("Digest: %d postings and %d closures since %s (%d new this run)",
                 len(window), len(closed_list), since, len(new_jobs))
        if notify.post_issue(window, health.summary(), closed_list,
                             digest_floor, unresolved, discovered=discovered,
                             screen_stats=screen_stats, theme=config.get("theme"),
                             window_hours=hours, chronic=chronic, **weekly):
            digest_sent = True
            for r in closed_list:
                r["closed_notified"] = str(r.get("closed", ""))[:10]
            announced(seen, window)
            state_mod.save(seen)
            mark = state_mod.mark_digest if window or closed_list else state_mod.mark_outage
            mark(now.strftime("%Y-%m-%dT%H:%M:%SZ"))
            if weekly_due:
                state_mod.mark_weekly(eval_sample.week(now))
                eval_tracks.record(now, weekly["sample"], weekly["tracks"])
    else:
        log.info("No new or closed postings since the last digest; skipping notification.")
    metrics.add(started=started, now=datetime.now(timezone.utc), archive=archive, raw=raw,
                merged=merged, new_ids=new_ids, before=bands_before, seen=seen, screen_stats=screen_stats,
                scored=len(to_score), health=health.summary(), digest=digest_sent,
                chunk=triage.CHUNK)


def newly_chronic(c: dict, since: str) -> bool:
    return c["reached"].replace(" ", "T") > since[:16]


def announced(seen: dict, window: list[dict]) -> None:
    """Clear the marks that put a record in the digest just sent."""
    for r in seen.values():   # announced, or not worth a line
        r.pop("reopened_at", None)
    for r in window:
        if r.get("band"):
            r.pop("digest_unrated", None)
        else:
            r["digest_unrated"] = True


def weekly_checks(config: dict, seen: dict, archive: list[dict], rejected: list[Job],
                  now: datetime) -> dict:
    """The weekly sections, by notify.build_digest argument: samples to
    grade and archived records for hand-checking (the filters' false
    negatives are invisible otherwise), and what the sources left unread."""
    import random
    archived = [r for r in seen.values()
                if r.get("lowscore") or (not r.get("active", True)
                                         and r.get("score") is not None
                                         and r["score"] < 25)]
    return {
        "benchmark": app_benchmark.weekly(config, seen),
        "sample": eval_sample.draw(seen, int(config.get("eval_sample_size", 0)), now),
        "tracks": eval_tracks.weekly(config, seen, archive, now,
                                     screen.load(), health.summary() + health.watched()),
        # Searches cut short where what was read was mostly on-topic:
        # weekly, as most sources are cut every day.
        "cut_searches": [s for s in health.summary() if s.get("missing")],
        "silent": health.silent_watch(config, seen),
        "audit_recs": random.sample(archived, min(10, len(archived))),
        # Nothing the screen rejects reaches state. Sample this run's rejects too.
        "reject_audit": [j.to_dict() for j in random.sample(rejected, min(10, len(rejected)))],
    }


def send_brief(config: dict, seen: dict, window: list[dict], since: str, hours: int,
               now: datetime) -> bool:
    """The brief daily digest: matches to act on and sources to fix. Sent
    when there is a possible or better match, or a main feed is down.
    Until one goes out the window stays open, so nothing is skipped."""
    worth = notify.worth_sending(window)
    if not worth and not notify.outage_due(health.summary(), now, DIGEST_GAP_HOURS):
        log.info("No possible or better match since the last digest; no digest sent")
        return False
    possible = notify.possible_rows(window)
    picks = triage.most_relevant(possible, notify.BRIEF_POSSIBLE) or possible[:notify.BRIEF_POSSIBLE]
    log.info("Digest: %d postings since %s; possible matches named: %s", len(window), since,
             "; ".join(f"{r.get('title', '')[:50]} @ {r.get('company', '')[:25]}" for r in picks) or "none")
    if not notify.post_brief(window, health.summary(), picks,
                             [c for c in health.chronic(config) if newly_chronic(c, since)],
                             config.get("theme"), hours):
        return False
    named = {id(c) for p in picks for c in p.get("_copies") or [p]}
    for r in window:   # the weekly report lists the others
        if r.get("band") == "possible" and id(r) not in named:
            r["report_due"] = True
    if worth:
        announced(seen, window)
    state_mod.save(seen)
    mark = state_mod.mark_digest if worth else state_mod.mark_outage
    mark(now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return True


def send_report(config: dict, seen: dict, archive: list[dict], rejected: list[Job],
                screen_stats: dict, closed_list: list[dict], discovered: list[dict],
                unresolved: list[dict], archive_floor: int, now: datetime) -> bool:
    """The weekly report beside brief digests, with the first run of each
    ISO week that may send one: possible matches no digest named, closures,
    and every check."""
    at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    others = [r for r in seen.values()
              if r.get("report_due") and r.get("active", True) and not r.get("applied")
              and r.get("band") == "possible"]
    weekly = weekly_checks(config, seen, archive, rejected, now)
    if not notify.post_issue(others, health.summary(), closed_list,
                             max(config.get("digest_min_score", 40), archive_floor),
                             unresolved, discovered=discovered, screen_stats=screen_stats,
                             theme=config.get("theme"), chronic=health.chronic(config),
                             report=True, **weekly):
        return False
    for r in closed_list:
        r["closed_notified"] = str(r.get("closed", ""))[:10]
    for r in seen.values():
        r.pop("report_due", None)
    state_mod.save(seen)
    state_mod.mark_weekly(eval_sample.week(now), at)
    eval_tracks.record(now, weekly["sample"], weekly["tracks"])
    return True


def dry_report(scored: list[Job], before: dict, seen: dict, new_ids: set, screen_stats: dict,
               silent: list[dict] | None = None) -> None:
    """What a dry run found: every posting scored this run with its band
    before and after, and the title screen's counts. Written to DRY_REPORT
    and logged; the workflow puts it in the run summary."""
    rows = []
    for j in scored:
        rec = seen.get(j.job_id) or {}
        rows.append({"title": j.title, "company": j.company, "source": j.source,
                     "kind": "new" if j.job_id in new_ids else "re-score",
                     "band_before": before.get(j.job_id), "band": rec.get("band"),
                     "score": rec.get("score"), "rationale": rec.get("rationale", ""),
                     "url": rec.get("url") or j.url})
    order = {b: i for i, b in enumerate(reversed(triage.BAND_ORDER))}
    rows.sort(key=lambda r: (order.get(r["band"], 99), r["company"]))
    counts = {b: sum(1 for r in rows if r["band"] == b) for b in reversed(triage.BAND_ORDER)}
    DRY_REPORT.parent.mkdir(parents=True, exist_ok=True)
    DRY_REPORT.write_text(json.dumps({"screen": screen_stats, "bands": counts, "scored": rows,
                                      "silent_watch": silent or []},
                                     indent=1) + "\n")
    log.info("DRY RUN: scored %d (%s); title screen %s; no digest posted",
             len(rows), ", ".join(f"{b} {n}" for b, n in counts.items() if n), screen_stats)


if __name__ == "__main__":
    main()

