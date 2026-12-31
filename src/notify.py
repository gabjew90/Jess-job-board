"""Notification: post the day's new postings as a GitHub Issue.

Uses the workflow's own GITHUB_TOKEN — no extra secrets. Locally (no token)
the digest is just printed.
"""
import logging
import re
import os
from datetime import date, datetime, timedelta, timezone

import requests

from .models import Job
from . import eval_sample, eval_tracks, health, state, themes
from .util import best_link
from .dashboard import BAND_SCORE, GROUP_NAMES, REPO, _band, _merge_similar, _reason, place_summary

POSSIBLE_CAP = 25  # one-line rows per lower rating before "…and N more"
REPORT_CAP = 60      # the same in the weekly report, most relevant first
SPOTLIGHT: re.Pattern | None = None   # config "spotlight", set by main
BRIEF_POSSIBLE = 3   # possible matches a brief digest names (owner, 2026-12-30)


def dashboard_url() -> str:
    """The GitHub Pages URL for this repo's dashboard, derived from the
    repository so a fork points at its own board rather than the original."""
    from .dashboard import REPO  # noqa: PLC0415 - read at call time so tests can patch it
    repo = os.environ.get("GITHUB_REPOSITORY") or REPO
    owner, _, name = repo.partition("/")
    return f"https://{owner}.github.io/{name}/"

log = logging.getLogger(__name__)


MAX_BODY = 65000    # GitHub refuses an issue body over 65,536 characters


def _esc(text: str, limit: int = 0) -> str:
    text = (text or "").replace("\n", " ").strip()
    text = text[:limit] + "…" if limit and len(text) > limit else text
    # Escaped after the cut, so a cut never splits an escape; a bare "["
    # left by the cut would break the link it sits in.
    return re.sub(r"([|\[\]])", r"\\\1", text)


def _dots(*parts: str) -> str:
    """' · a · b' for the non-empty parts: some postings carry no company."""
    return "".join(f" · {p}" for p in parts if p)


def _place(r: dict, limit: int = 34) -> str:
    first, more = place_summary(r)
    return _esc(first, limit) + (f" +{more}" if more else "")


def _each(r: dict) -> str:
    """A merged row's postings, each under its own link."""
    copies = r.get("_copies") or []
    return (f"{len(copies)} postings: " + " · ".join(
        f"[{_esc(place_summary(c)[0], 34) or _esc(c.get('title'), 34)}]({best_link(c)})" for c in copies)
        if copies else "")


def _listed_for(r: dict) -> str:
    """How long a closed posting was open: from its posted date or first
    sighting, whichever is earlier, to closing. Bad dates give ''."""
    starts = []
    for k in ("date_posted", "first_seen"):
        try:
            starts.append(date.fromisoformat(str(r.get(k))[:10]))
        except ValueError:
            pass
    try:
        days = (date.fromisoformat(str(r.get("closed"))[:10]) - min(starts)).days
    except ValueError:
        return ""
    if days < 0:
        return ""
    if days < 1:
        return "listed under a day"
    if days < 14:
        return f"listed {days} day{'s' if days != 1 else ''}"
    if days < 60:
        return f"listed {round(days / 7)} weeks"
    return f"listed {round(days / 30)} months"


QUIET_DAYS = 14


def _quiet_board(s: dict) -> bool:
    """One employer's board ('workday:blackstone') empty for two weeks or
    more: no openings that match, not news every day. A board that went
    empty recently still shows, since that is how a block or a redesign
    looks. Job-site feeds ('jobspy:indeed', 'edged:all') always show."""
    from datetime import date, timedelta
    source = s["source"]
    if ":" not in source or source.endswith(":all") or source.split(":", 1)[0] in ("jobspy", "edged"):
        return False
    last = s.get("last_results")
    return not last or last < (date.today() - timedelta(days=QUIET_DAYS)).isoformat()


def _reopened(r: dict) -> bool:
    """Reopened since the last digest it was in (main clears the mark)."""
    return bool(r.get("reopened_at"))


def _lead_order(r: dict):
    """New roles before reopened ones, then _spot_first."""
    return (_reopened(r), _spot_first(r))


def _closed_worth(r: dict) -> bool:
    return bool(r.get("applied")) or _band(r) in ("top", "strong")


def _rev_date(d: str) -> str:
    return "".join(chr(255 - ord(c)) for c in (d or "0000-00-00"))


def _newest(r: dict):
    """Order within a rating: newest posted first (first-seen when the
    posting gave no date), then postings with pay, matching the dashboard;
    no sub-band precision implied."""
    return (_rev_date(r.get("date_posted") or r.get("first_seen", "")),
            not r.get("pay"))


def _spot_first(r: dict):
    """Best matches (config "spotlight") lead their rating, then newest."""
    return (not r.get("spotlight"), _newest(r))


def _above_floor(records: list[dict], digest_floor: int) -> list[dict]:
    """The records the digest itemizes: unscored ones and those at or above
    the floor. Clear misfits are only counted."""
    return [r for r in records if r.get("score") is None or r["score"] >= digest_floor]


def relevance(r: dict):
    """Order for possible matches when the model has not picked them
    (triage.most_relevant): a title matching config "spotlight" (the record's
    own mark is for top roles only), then a priority topic, then the right
    level, then newest."""
    return (not (SPOTLIGHT and SPOTLIGHT.search(r.get("title") or "")), not r.get("priority"), not r.get("seniority_match"), _newest(r))


def possible_rows(records: list[dict]) -> list[dict]:
    """One row per possible role, best first by `relevance`."""
    return sorted(_merge_similar([r for r in records if _band(r) == "possible"]), key=relevance)


def worth_sending(records: list[dict]) -> bool:
    """Whether a brief digest has anything to say: a possible or better
    match, or postings that went unrated because scoring failed."""
    return any(_band(r) in ("top", "strong", "possible") or r.get("score") is None for r in records)


def _fit_tables(groups: dict[str, list[dict]], th: dict) -> list[str]:
    """Top and strong roles: a full row each, with the rationale."""
    lines = []
    for band in ("top", "strong"):
        if not groups.get(band):
            continue
        lines.append(f"\n## {th['icons'][band]} {GROUP_NAMES[band]}\n")
        lines.append("| Role | Company | Location | Mode | Pay | Posted |")
        lines.append("|---|---|---|---|---|---|")
        for r in sorted(groups[band], key=_lead_order):
            why = _reason(r)
            rationale = f"<br><sub>{_esc(why, 160)}</sub>" if why else ""
            if _reopened(r):
                rationale = " 🔁 open again" + rationale
            if each := _each(r):
                rationale += f"<br><sub>{each}</sub>"
            lines.append(
                f"| [{_esc(r.get('title'), 70)}]({best_link(r)}){rationale} "
                f"| {_esc(r.get('company'))} | {_place(r)} "
                f"| {r.get('work_mode', '')} | {_esc(r.get('pay'), 45)} | {r.get('date_posted', '')} |")
    return lines


def _stale_cache(health_summary: list[dict] | None) -> list[str]:
    if late := cache_late(health_summary):
        return [f"> ⚠️ **Workday postings are stale**: {late}. Every Workday employer's "
                "postings and closures are as of then; check the laptop's "
                "\"Workday cache\" task.", ""]
    return []


def _banner(th: dict) -> list[str]:
    return [f"[![{th['tagline']}]({dashboard_url()}banner.svg)]({dashboard_url()})", ""]


def _to_fix(health_summary: list[dict] | None, chronic: list[dict] | None) -> list[str]:
    """The source problems that need someone: a main feed or most of a
    provider's boards down, and a strategic employer's source on the day it
    has failed health.CHRONIC_RUNS runs in a row. The rest is weekly."""
    lines = []
    for name in outages(health_summary):
        rows = [s for s in health_summary or [] if s["status"] in ("failed", "empty")
                and (s["source"].split(" (")[0].replace("jobspy:", "") == name
                     or s["source"].startswith(name + ":"))]
        error = next((e for s in rows if (e := re.sub(r" for url: \S+", "", s.get("error") or ""))), "")
        lines.append(f"- **`{name}` is down** ({_esc(error, 90) or 'returned nothing'}). "
                     "New postings from it are not arriving; last results "
                     f"{max((s.get('last_results') or '' for s in rows), default='') or 'never'}")
    for s in chronic or []:
        if s.get("strategic") and s["source"].split(":", 1)[0] not in outages(health_summary):
            error = re.sub(r" for url: \S+", "", s.get("error") or "")
            lines.append(f"- **{_esc(s.get('company') or s['source'])}** (`{s['source']}`) has failed "
                         f"{s['runs']} runs in a row" + (f" ({_esc(error, 90)})" if error else "")
                         + f"; last results {s.get('last_results') or 'never'}")
    return ["\n## ⚠️ Needs a fix\n", *lines] if lines else []


def build_brief(records: list[dict], health_summary: list[dict] | None = None,
                picks: list[dict] | None = None, chronic: list[dict] | None = None,
                theme: str | None = None, window_hours: int = 24) -> str:
    """The daily digest when config "digest_brief" is on (owner,
    2026-12-30): every top and strong match, the BRIEF_POSSIBLE most
    relevant possible ones (`picks`), source outages that need someone, and
    the board link. The rest waits for the weekly report (build_digest with
    `report`)."""
    th = themes.get(theme)
    lines = _banner(th) + _stale_cache(health_summary)
    groups = {b: _merge_similar([r for r in records if _band(r) == b]) for b in ("top", "strong")}
    possible = possible_rows(records)
    picks = (possible if picks is None else picks)[:BRIEF_POSSIBLE]
    unrated = sum(1 for r in records if r.get("score") is None)
    since = f"in the last {window_hours}h" if window_hours <= 24 else "since the last digest"
    if not (groups["top"] or groups["strong"]):
        lines.append(f"No new top or strong match {since}.")
    lines += _fit_tables(groups, th)
    if picks:
        lines.append(f"\n## {th['icons']['possible']} Possible: "
                     + (f"the {len(picks)} most relevant of {len(possible)}"
                        if len(possible) > len(picks) else "worth a look") + "\n")
        for r in picks:
            why = _reason(r)
            lines.append(f"- [{_esc(r.get('title'), 70)}]({best_link(r)})"
                         + _dots(_esc(r.get("company")), _place(r), _esc(r.get("pay"), 45))
                         + (f"<br><sub>{_esc(why, 180)}</sub>" if why else "")
                         + (f"<br><sub>{each}</sub>" if (each := _each(r)) else ""))
    if unrated:
        lines.append(f"\n⏳ {unrated} new posting{'s' if unrated != 1 else ''} could not be rated this "
                     "run (scoring failed). They return in a digest once rated.")
    lines += _to_fix(health_summary, chronic)
    lines.append(f"\n---\n**[Open the full board]({dashboard_url()})** for every other match. "
                 "Closures, checks and source details come in the weekly report.")
    return "\n".join(lines)


def build_digest(records: list[dict],
                 health_summary: list[dict] | None = None,
                 closed_recs: list[dict] | None = None,
                 digest_floor: int = 40,
                 unresolved: list[dict] | None = None,
                 audit_recs: list[dict] | None = None,
                 discovered: list[dict] | None = None,
                 reject_audit: list[dict] | None = None,
                 screen_stats: dict | None = None,
                 theme: str | None = None,
                 window_hours: int = 24,
                 cut_searches: list[dict] | None = None,
                 silent: list[dict] | None = None,
                 benchmark: dict | None = None,
                 chronic: list[dict] | None = None,
                 sample: list[dict] | None = None, tracks: dict | None = None,
                 report: bool = False, report_cap: int = REPORT_CAP) -> str:
    """Render the digest from STATE RECORDS covering a rolling window, so a
    posting appears in every digest for 24h. Runs fire several times a day
    (GitHub's cron is erratic); a run-scoped digest meant anything found
    between two digests could be missed entirely. `report` renders the
    weekly report that goes with brief digests (build_brief): `records` are
    then the week's possible matches, most relevant first."""
    th = themes.get(theme)
    lines = _banner(th) + _stale_cache(health_summary)
    # Digest floor: don't itemize clear misfits, just count them.
    visible = _above_floor(records, digest_floor)
    omitted = len(records) - len(visible)
    groups: dict[str, list[dict]] = {}
    for r in visible:
        groups.setdefault(_band(r) or "", []).append(r)
    counts = " · ".join(f"{th['icons'][b]} **{len(groups[b])}** {b}"
                        for b in GROUP_NAMES if groups.get(b))
    if groups.get(""):
        counts += f"{' · ' if counts else ''}⏳ **{len(groups[''])}** not yet rated"
    # One row for a role posted several times, as on the board; the counts
    # above are postings.
    groups = {b: _merge_similar(rs) for b, rs in groups.items()}
    since = f"in the last {window_hours}h" if window_hours <= 24 else "since the last digest"
    if report:
        lines.append("What the daily digests left out this week: the other possible matches, "
                     "closures, samples to grade and source checks. Nothing here is urgent. "
                     f"**[Open the full board]({dashboard_url()})**\n")
    else:
        lines.append(f"{counts or 'Nothing above the floor'} {since}. "
                     f"**[Open the full board]({dashboard_url()})** for every top and strong "
                     "fit, recent others and one-tap feedback.\n")
    # Top and strong roles get a full row with the rationale, lower ones a
    # line each. Rated weak and misfit roles sit below the digest floor and
    # only count toward `omitted`; their sections catch legacy records that
    # carry just a number above the floor (40-44 reads as weak).
    lines += _fit_tables(groups, th)
    for band, heading in (("possible", None), ("weak", None), ("misfit", None), ("", "Not yet rated")):
        rows = sorted(groups.get(band, []), key=relevance if report else _newest)
        if not rows:
            continue
        name = heading or GROUP_NAMES[band]
        icon = th["icons"].get(band, "⏳")
        lines.append(f"\n## {icon} {name}\n")
        cap = report_cap if report else POSSIBLE_CAP
        for r in rows[:cap]:
            pay = f" · {_esc(r.get('pay'), 45)}" if r.get("pay") else ""
            lines.append(f"- [{_esc(r.get('title'), 70)}]({best_link(r)})"
                         + _dots(_esc(r.get('company')), _place(r)) + pay
                         + (f"<br><sub>{each}</sub>" if (each := _each(r)) else ""))
        if len(rows) > cap:
            lines.append(f"- …and {len(rows) - cap} more on the board")
    if omitted:
        lines.append(f"\n_{omitted} lower-rated posting{'s' if omitted != 1 else ''} "
                     f"not listed; the board has them._")
    if records and all(r.get("score") is None for r in records):
        lines.append("\n_Unscored run (triage unavailable)._")
    if closed_recs:
        # Only closures worth a line: top and strong roles, and anything
        # applied to. The rest are counted.
        worth = sorted((r for r in closed_recs if _closed_worth(r)),
                       key=lambda r: -BAND_SCORE.get(_band(r), -1))
        rest = len(closed_recs) - len(worth)
        lines.append(f"\n## 🚫 Closed since the last {'report' if report else 'digest'}\n")
        for r in worth[:30]:
            band = _band(r)
            note = ", ".join(x for x in ("you applied" if r.get("applied") else "",
                                         band, _listed_for(r)) if x)
            lines.append(f"- ~~{_esc(r.get('title', ''), 70)}~~" + _dots(_esc(r.get('company', '')))
                         + (f" ({note})" if note else ""))
        if len(worth) > 30:
            lines.append(f"- …and {len(worth) - 30} more good fits")
        if rest:
            lines.append(f"- {rest} lower-rated role{'s' if rest != 1 else ''} closed")
    if audit_recs:
        lines.append("\n## 🧪 Weekly check: archived roles\n")
        lines.append("A random sample of roles the watcher rated misfit and "
                     "archived. If one looks wrong, file feedback on it.")
        for r in audit_recs:
            why = _reason(r)
            lines.append(f"- [ ] [{_esc(r.get('title', ''), 60)}]({best_link(r)})"
                         + _dots(_esc(r.get('company', '')))
                         + (f"<br><sub>{_esc(why, 140)}</sub>" if why else ""))
    if reject_audit:
        lines.append("\n## 🧪 Weekly check: skipped titles\n")
        stats = ""
        if (screen_stats or {}).get("screened"):
            stats = (f" This run it read {screen_stats['screened']} titles, kept "
                     f"{screen_stats['rescued']} that a keyword match alone would "
                     f"have skipped, and skipped {screen_stats['dropped']} that "
                     f"keywords alone would have kept.")
        lines.append("A random sample of postings the watcher skipped on their "
                     "title, before rating them. Skipped postings never reach "
                     "the board, so this is the only place to spot a miss. If one "
                     f"should have been rated, file feedback.{stats}")
        for r in reject_audit:
            lines.append(f"- [ ] [{_esc(r.get('title', ''), 60)}]({best_link(r)})"
                         + _dots(_esc(r.get('company', '')), _place(r, 30)))
    if discovered:
        lines.append("\n## 🔗 New careers pages tracked\n")
        lines.append("These companies kept showing up through job sites, so the "
                     "watcher now reads their own careers pages: direct links, "
                     "full descriptions, and closures spotted within a day or two.")
        lines += [f"- **{d['company']}** ({str(d['provider']).title()})"
                  for d in discovered]
    # Each company is probed once per 30 days, so this is its only mention.
    if unresolved:
        lines.append("\n## 🔭 No careers page found\n")
        lines.append("Good roles from these companies reach the watcher only "
                     "through Indeed, so links and closures can lag. It checks "
                     "again every 30 days.")
        for u in sorted(unresolved, key=lambda u: -(u.get("score") or 0)):
            lines.append(f"- **{_esc(u['company'])}** ({_esc(u.get('title', ''), 55)})")
    # "truncated" is on the board only: it is most sources, every day.
    unhealthy = [s for s in health_summary or [] if s["status"] not in ("ok", "truncated")
                 and not (s["status"] == "empty" and _quiet_board(s))]
    if unhealthy:
        lines.append("\n## ⚠️ Source issues\n")
        # One provider failing across many boards is one problem, and a big
        # one: say so in a line (forty Workday 429 lines went unread for
        # twelve days in 2026-11).
        failed: dict[str, list[dict]] = {}
        for s in unhealthy:
            if s["status"] == "failed" and ":" in s["source"]:
                failed.setdefault(s["source"].split(":", 1)[0], []).append(s)
        for provider, group in failed.items():
            total = sum(1 for s in health_summary or []
                        if s["source"].startswith(provider + ":"))
            # Only an outage: most of the provider's boards. A few boards
            # failing for their own reasons keep their own lines.
            if len(group) < 4 or len(group) * 2 <= total:
                continue
            last = max((s["last_results"] or "" for s in group), default="") or "never"
            error = re.sub(r" for url: \S+", "", group[0]["error"] or "")[:80]
            lines.append(f"- **`{provider}`: {len(group)} of {total} boards failed** ({error}). "
                         f"New postings from them are not arriving; last results {last}")
            unhealthy = [s for s in unhealthy if s not in group]
        # Still delivering, so one line for all of them, after the rest.
        partial = [s for s in unhealthy if s["status"] == "partial"]
        unhealthy = [s for s in unhealthy if s not in partial]
        for s in unhealthy:
            detail = s["error"] or "returned 0 results"
            lines.append(f"- `{s['source']}`: {s['status']} ({detail[:120]}) — "
                         f"last results {s['last_results'] or 'never'}")
        if partial:
            # "3 of 7 searches failed" is enough; the watch names companies.
            brief = lambda s: ((s["error"] or "")[:120] if s["source"].startswith("indeed-watch")  # noqa: E731
                               else (s["error"] or "").split(": ")[0])
            lines.append("- Partly checked: "
                         + ", ".join(f"`{s['source']}` ({brief(s)})" for s in partial))
    if chronic:
        lines.append("\n## 🧯 Sources failing run after run\n")
        lines.append(f"Each failed its last {health.CHRONIC_RUNS} or more runs. Listed the day it "
                     "starts and weekly while it lasts. Nothing is retired "
                     "automatically: fix it, or retire it once another source is shown "
                     "to cover the same roles (★ strategic employer).")
        for s in chronic[:15]:
            error = re.sub(r" for url: \S+", "", s.get("error") or "")[:90]
            lines.append(f"- {'★ ' if s.get('strategic') else ''}`{s['source']}`: "
                         f"{s['runs']} runs since {s['since'][:10]}, last results "
                         f"{s.get('last_results') or 'never'}" + (f" ({_esc(error)})" if error else ""))
        if len(chronic) > 15:
            lines.append(f"- …and {len(chronic) - 15} more on the board's source table")
    if cut_searches:
        lines.append("\n## 🔎 Weekly check: searches cut short\n")
        lines.append("These employers' searches stopped at their page limit while most of "
                     "what they read was on-topic, so more relevant roles are likely past it. "
                     "Narrower search terms for an employer fix this.")
        for s in sorted(cut_searches, key=lambda s: -s.get("count", 0))[:10]:
            lines.append(f"- `{s['source']}`: {s['missing']}")
        if len(cut_searches) > 10:
            lines.append(f"- …and {len(cut_searches) - 10} more on the board's source table")
    if silent:
        lines.append("\n## 🔇 Weekly check: watched employers with no Indeed results\n")
        lines.append(f"No results from the Indeed watch in each of the last {health.SILENT_RUNS} runs. "
                     "A zero is not a reason to drop an employer; what it means differs:")
        for kind in ("unverified", "name mismatch", "own site failing", "query failing",
                     "own site not run", "quiet lately", "own site empty", "covered directly"):
            group = [s for s in silent if s["class"] == kind]
            if group:
                lines.append(f"- **{kind}** ({len(group)}): " + "; ".join(
                    s["company"] + (f" ({s['note']})" if s["note"] and kind != "unverified" else "")
                    for s in group))
    now = datetime.now(timezone.utc)
    graded = lambda r: (f"- [{_esc(r.get('title'), 70)}]({best_link(r)})"
                        + _dots(_esc(r.get("company")), _place(r)))
    taps = lambda r: (f" — [✓ yes]({eval_sample.grade_url(REPO, r, 'yes', now)}) · "
                      f"[✗ no]({eval_sample.grade_url(REPO, r, 'no', now)})")
    if sample:
        lines.append("\n## 🎯 Weekly sample: would you want to see these?\n")
        lines.append("A few postings drawn at random across the ratings, to measure the "
                     "board, not to steer it: one tap each, nothing else needed. The "
                     "answers never change a rating.")
        for r in sample:
            lines.append(graded(r) + f" · rated {r.get('band')}" + taps(r))
    if tracks and tracks["rejects"]:
        lines.append("\n## 🎯 Weekly sample: rightly filtered out?\n")
        lines.append("Postings the filters turned away before any rating. Tap ✓ if you "
                     "would have wanted to see it.")
        for r in tracks["rejects"]:
            lines.append(graded(r) + f" · {r['_path'].replace('_', ' ')}" + taps(r))
    if tracks and tracks["checks"]:
        lines.append("\n## 🎯 Weekly check: employers' own listings against the board\n")
        lines.append("A sample of each employer's public list, which the watcher does not "
                     "otherwise read. Most large employers' roles are left unfetched on purpose.")
        lines += [f"- {_esc(eval_tracks.coverage_line(c))}" for c in tracks["checks"]]
        if tracks["absent"]:
            lines.append("\nNot fetched this run and not on record. Would you want to see these?\n")
            lines += [graded(r) + taps(r) for r in tracks["absent"]]
    if benchmark and (benchmark.get("pending") or benchmark.get("lost")):
        lines.append("\n## 🎯 Weekly check: applications\n")
        if benchmark.get("lost"):
            lines.append("**Today's filters would lose a role you applied to** "
                         "(eval/applications.json): "
                         + ", ".join(f"`{r['id']}` ({r['gate']})" for r in benchmark["lost"]))
        if benchmark.get("pending"):
            lines.append("Applications not yet in the benchmark, with what the stored "
                         "evidence suggests. Confirm each into eval/applications.json "
                         "(`python -m src.app_benchmark`).")
            for a in benchmark["pending"][:10]:
                lines.append(f"- {a['applied']} {_esc(a['company'])}: {_esc(a['title'], 70)}"
                             f" — {a['suggested']} ({_esc(a['why'], 120)})")
    # Not a bare URL in _italics_: mail apps autolinked the plain-text part
    # with the closing "_" attached, a 404. docs/404.html catches the rest.
    lines.append(f"\n---\n[Full board: every top and strong fit, plus recent others]({dashboard_url()})")
    return "\n".join(lines)




def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip(" ,-–") + "…"


def digest_title(records: list[dict], closed_recs: list[dict] | None = None,
                 digest_floor: int = 40, theme: str | None = None,
                 lead: dict | None = None) -> str:
    """The issue title, which is also the notification email's subject, so
    it leads with the best role (owner, 2026-10-02): "⚡ Top fit: Senior
    Product Manager at Google (+2 top, 5 strong)". The role named is the
    first row of the digest's best section, new roles before reopened ones. The tally comes last: a phone
    inbox may cut it, and the role matters more. GitHub adds the repo name
    and issue number around the title. `lead` is the possible match a brief
    digest puts first, named when nothing better came."""
    th = themes.get(theme)
    visible = _above_floor(records, digest_floor)
    groups: dict[str, list[dict]] = {}
    for r in visible:
        groups.setdefault(_band(r) or "", []).append(r)
    unrated = len(groups.get("", []))
    # Weak roles (legacy scores just above the floor) never headline.
    band = next((b for b in ("top", "strong", "possible")
                 if any((r.get("title") or "").strip() for r in groups.get(b, []))), None)
    if band:
        best = next(r for r in sorted(groups[band], key=_lead_order)
                    if (r.get("title") or "").strip())
        if band == "possible" and lead and (lead.get("title") or "").strip():
            best = lead
        role = _short(best["title"], 45)
        if (best.get("company") or "").strip():
            role += f" at {_short(best['company'], 25)}"
        if _reopened(best):
            role += " (open again)"
        label = {"top": "Top fit", "strong": "Strong fit"}.get(band, "Possible fit")
        others = [f"{len(groups.get(b, [])) - (b == band)} {b}" for b in ("top", "strong")
                  if len(groups.get(b, [])) - (b == band) > 0]
        if unrated:
            others.append(f"{unrated} unrated")
        title = f"{th['icons'][band]} {label}: {role}" + (f" (+{', '.join(others)})" if others else "")
    elif unrated:
        title = f"⏳ {unrated} new posting{'s' if unrated != 1 else ''}, not yet rated"
    else:
        title = "Job watch: no new fits"
    worth = sum(1 for r in closed_recs or [] if _closed_worth(r))
    if worth:
        title += f" · {worth} good fit{'s' if worth != 1 else ''} closed"
    return title


def outages(health_summary: list[dict] | None) -> list[str]:
    """The sources whose loss hides a large part of the market: a main feed
    that failed or returned nothing at all, and a provider most of whose
    boards failed. One employer's board is not one of them."""
    down = [s["source"].split(" (")[0].replace("jobspy:", "") for s in health_summary or []
            if s["status"] in ("failed", "empty") and not s.get("count")   # a late cache still delivers
            and (":" not in s["source"] or s["source"] == "jobspy:indeed")]
    by: dict[str, list[bool]] = {}
    for s in health_summary or []:
        if ":" in s["source"]:
            by.setdefault(s["source"].split(":", 1)[0], []).append(s["status"] == "failed")
    down += [p for p, fails in by.items() if len(fails) >= 4 and sum(fails) > len(fails) / 2]
    if "workday" in down and "workday-cache" in down:   # one cause
        down.remove("workday-cache")
    return down


def outage_due(health_summary: list[dict] | None, now: datetime, gap_hours: int) -> bool:
    """On a day with nothing new, only a main feed being down is worth a
    mail: silence would look the same as a quiet market. Once a day."""
    if not outages(health_summary):
        return False
    last = state.last_outage()
    return not last or now - datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc) >= timedelta(hours=gap_hours)


def cache_late(health_summary: list[dict] | None) -> str | None:
    """The Workday cache's complaint when the run used a cache past
    workday.CACHE_LATE_HOURS (the laptop's daily fetch did not publish), or
    None. A cache past CACHE_MAX_AGE_HOURS is not used at all, and
    `outages` reports that."""
    for s in health_summary or []:
        if s["source"] == "workday-cache" and s["status"] == "failed" and s.get("count"):
            return s.get("error") or "the daily fetch did not publish"
    return None


def _outage_flag(health_summary: list[dict] | None) -> str:
    """' · ⚠️ workday down' for the subject line: the one kind of source
    issue that must not sit unread. A late Workday cache is flagged too."""
    down = outages(health_summary)
    flag = f" · ⚠️ {', '.join(down)} down" if down else ""
    if cache_late(health_summary) and "workday" not in down:
        flag += " · ⚠️ workday cache late"
    return flag


def post_issue(records: list[dict],
               health_summary: list[dict] | None = None,
               closed_recs: list[dict] | None = None,
               digest_floor: int = 40,
               unresolved: list[dict] | None = None,
               audit_recs: list[dict] | None = None,
               discovered: list[dict] | None = None,
               reject_audit: list[dict] | None = None,
               screen_stats: dict | None = None,
               theme: str | None = None,
               window_hours: int = 24,
               cut_searches: list[dict] | None = None,
               silent: list[dict] | None = None,
               benchmark: dict | None = None,
               chronic: list[dict] | None = None,
               sample: list[dict] | None = None, tracks: dict | None = None,
               report: bool = False) -> bool:
    """Post the digest issue, or the weekly report (`report`); True when
    GitHub created it."""
    if report:
        title = (f"🗓️ Weekly report: {len(records)} other possible match{'es' if len(records) != 1 else ''}, "
                 "closures and checks")
    else:
        title = digest_title(records, closed_recs, digest_floor, theme) + _outage_flag(health_summary)
    build = lambda t: build_digest(records, health_summary, closed_recs,
                                   digest_floor, unresolved, audit_recs, discovered,
                                   reject_audit, screen_stats, theme, window_hours, cut_searches,
                                   silent, benchmark, chronic, sample, t, report)
    try:
        body = build(tracks)
        problem = "too long" if tracks and len(body) > MAX_BODY else ""
    except Exception as e:  # noqa: BLE001 — retried without tracks, which raises if they were not at fault
        body, problem = "", str(e) or type(e).__name__
    if problem:
        # The evaluation sections never cost the digest. Emptied in place, so
        # the evaluation log does not say the postings were shown.
        log.warning("Digest sent without evaluation tracks B and C: %s", problem)
        for key in ("rejects", "absent"):
            (tracks or {}).get(key, []).clear()
        body = build(None)
    if report and len(body) > MAX_BODY:
        body = build_digest(records, None, closed_recs, digest_floor, unresolved, discovered=discovered,
                            sample=sample, theme=theme,
                            report=True, report_cap=POSSIBLE_CAP)

    return _post(title, body)


def post_brief(records: list[dict], health_summary: list[dict] | None = None,
               picks: list[dict] | None = None, chronic: list[dict] | None = None,
               theme: str | None = None, window_hours: int = 24) -> bool:
    """Post the brief daily digest (build_brief); True when GitHub created it."""
    lead = next(iter(picks if picks is not None else possible_rows(records)), None)
    # Weak and misfit records are not in it, so they are not in the title.
    title = digest_title([r for r in records if _band(r) in ("top", "strong", "possible")
                          or r.get("score") is None], None, 0, theme, lead)
    return _post(title + _outage_flag(health_summary),
                 build_brief(records, health_summary, picks, chronic, theme, window_hours))


def _post(title: str, body: str) -> bool:
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        log.info("No GITHUB_TOKEN/GITHUB_REPOSITORY; printing digest instead.\n\n%s\n%s", title, body)
        return False

    resp = requests.post(
        f"https://api.github.com/repos/{repo}/issues",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
        json={"title": title, "body": body, "labels": ["job-digest"]},
        timeout=30,
    )
    if resp.status_code == 201:
        log.info("Posted digest issue: %s", resp.json().get("html_url"))
        return True
    log.warning("Failed to post issue (%s): %s", resp.status_code, resp.text[:500])
    return False

