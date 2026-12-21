"""Evaluation tracks B and C: what the ranking sample (track A,
src/eval_sample.py) cannot see, since it draws only from postings that were
stored and scored.

B, filtering: a few postings a week that the gates turned away, drawn from
the run archive. The groups are drawn and counted apart, never pooled: they
are chosen to find mistakes, so their "yes" rates are not the rate for all
rejects.

C, discovery: the employer's own sitemap, which production never reads,
against what the run fetched. No search terms, no search endpoint, no paging,
so a blind spot in those shows up as a posting we never collected. A random
sample of the sitemap is looked up page by page; the owner grades a few that
are missing. Employers rotate (config "coverage_sitemaps").

Neither uses a rating, a model or the owner's filter terms, and grades never
reach the scorer. What was shown is kept in state/eval_log.json, so an
ungraded posting stays an unknown. eval/README.md has the reading guide.
"""
import hashlib
import json
import logging
import random
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from html import unescape
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

import requests

from . import health as health_mod
from .eval_sample import week
from .util import company_key

log = logging.getLogger(__name__)
LOG = Path("state/eval_log.json")

# Broad on purpose, and kept apart from the config's filter terms: a title
# worth a look, whatever the filters think of it.
LEAD = re.compile(
    r"energy|power|electri|grid|utilit|batter|storage|solar|nuclear|fuel|turbine|cooling|"
    r"thermal|hvac|data.?cent|facilit|infrastructure|site (selection|development)|real estate|"
    r"procure|sourcing|supply|capacity|sustainab|climate|carbon|product|program|portfolio|"
    r"interconnect|transmission|substation|switchgear|\bland\b|commodit|origination|"
    r"strateg|partner|business develop|commercial|market|chief|head|director|principal|\bvp\b|"
    r"vice president", re.I)
# Trades and trainees swamp the rest at utilities and manufacturers. They
# stay in the "any" draws.
TRADE = re.compile(r"technician|mechanic\b|electrician|operator|installer|welder|machinist|"
                   r"intern\b|internship|apprentice|trainee|co.?op\b", re.I)
DOMAIN = re.compile(
    r"megawatt|\bMW\b|gigawatt|\bGW\b|substation|switchgear|power purchase|interconnect|"
    r"energy storage|batter(?:y|ies)|microgrid|data cent(?:er|re)|power (?:generation|systems|"
    r"delivery|distribution)|utility", re.I)

GROUPS = {"keyword": {"keyword_reject", "passed_over", "excluded"},
          "screen": {"screen_drop"},
          "remembered": {"remembered_drop", "dropped_again"}}
AGENT = {"User-Agent": "Mozilla/5.0 (compatible; coverage-check)"}
TROUBLE = {"failed": "failed", "empty": "returned nothing", "partial": "partly failed"}
PAGES_PER_EMPLOYER = 30     # sitemap postings looked up a week, each
EMPLOYERS_PER_WEEK = 3
FRESH_DAYS = 2              # the Workday cache may be this old
TIME_LIMIT_S = 90           # an employer, between pages
HARD_LIMIT_S = 120          # ... and whatever it is doing: the digest waits for this
START = date(2026, 12, 21)  # rotations count weeks from here; ISO weeks restart in January


def _weeks(now: datetime) -> int:
    return (now.date() - START).days // 7


def is_lead(title: str) -> bool:
    return bool(LEAD.search(title)) and not TRADE.search(title)


# ---- B: rejects --------------------------------------------------------------

def draw_rejects(rows: list[dict], config: dict, size: int, now: datetime,
                 seen: dict | None = None) -> list[dict]:
    """Up to `size` turned-away postings, one from each pool in turn, one per
    company and title, and none whose company and title are on the board."""
    priority = {company_key(c) for key in ("tier1_employers", "target_employers")
                for c in config.get(key, [])}
    role = lambda r: (company_key(r.get("company", "")), _norm(r.get("title")))
    stored = {role(r) for r in rows if r["outcome"] != "turned_away"} | {
        role(r) for r in (seen or {}).values()}
    away = sorted((r for r in rows if r["outcome"] == "turned_away" and role(r) not in stored),
                  key=lambda r: r["job_id"])

    def group(name, *tests):
        return [r for r in away if r["path"] in GROUPS[name] and all(t(r) for t in tests)]

    at_priority = lambda r: company_key(r["company"]) in priority
    lead = lambda r: is_lead(r["title"])
    # The title says nothing of the domain; the posting's text does, twice.
    unconventional = lambda r: (not LEAD.search(r["title"]) and not TRADE.search(r["title"]) and len({
        m.lower() for m in DOMAIN.findall(r.get("description") or "")}) >= 2)
    pools = [("keyword/priority", group("keyword", at_priority, lead)),
             ("screen/any", group("screen")),
             ("remembered/priority", group("remembered", at_priority)),
             ("keyword/unconventional", group("keyword", unconventional)),
             ("keyword/any", group("keyword"))]
    rng = random.Random("B" + week(now))
    for _, pool in pools:
        rng.shuffle(pool)
    # More pools than slots: a different one goes without each week.
    turn = _weeks(now) % len(pools)
    pools = pools[turn:] + pools[:turn]
    out, taken = [], set()
    while len(out) < size and any(pool for _, pool in pools):
        for name, pool in pools:
            while pool and role(pool[-1]) in taken:
                pool.pop()
            if pool and len(out) < size:
                r = pool.pop()
                taken.add(role(r))
                out.append({k: r.get(k) for k in ("title", "company", "location", "url", "apply_url", "source")}
                           | {"_id": r["job_id"], "_shown": f"B:{name}", "_path": r["path"]})
    return out


# ---- C: discovery ------------------------------------------------------------

# A requisition code: letters and digits, however few ("JR-3747", "JR-94",
# "R2026-2427"), or 6+ digits alone ("92503877", GE Vernova's "26-2846"), so
# no five-digit zip code counts.
_REQ = re.compile(r"[A-Za-z]{1,4}(?:-\d{2,}|\d{3,})(?:-\d+)*|\d{2}-\d{4,}(?:-\d+)*|\d{6,}(?:-\d+)*")
_HEX = re.compile(r"(?=.*[A-Fa-f])(?=.*\d)(?:[0-9A-Fa-f]{32}|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})")
_ID_PARAM = re.compile(r"(?:gh_|rx_|career_)?(?:job|req|requisition|posting)?_?(?:req_)?j?id", re.I)
_AGGREGATORS = ("indeed.com", "linkedin.com")


def _code(text: str) -> str:
    """One spelling for a requisition: no dashes, no copy number. Workday
    adds "-1" when it posts one again; the number after a bare year
    (QTS's "R2026-15") is not a copy number; "JR-2026-1" has one."""
    short = re.sub(r"-\d{1,2}$", "", text)
    if re.search(r"\d{2}", short) and not re.fullmatch(r"[A-Za-z]*20\d\d", short):
        text = short
    return text.replace("-", "").upper()


def _ids(url: str) -> set[str]:
    """The employer's own ids in a posting link, read only where career sites
    put them: a whole path segment ("/job/JR-3747/"), the digits a segment
    opens with ("/893398782239-senior-engineer"), the end of a Workday path
    ("_JR-3747-1") and id parameters. Numbers inside a title or place (zip
    codes, "500-MW") and an aggregator's own ids are not read."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if any(host == a or host.endswith("." + a) for a in _AGGREGATORS):
        return set()
    segments = [x for x in unquote(parts.path).split("/") if x]
    out = set()
    if host.endswith(".myworkdayjobs.com"):
        while segments and segments[-1].lower() in ("apply", "applymanually", "autofillwithresume"):
            segments.pop()
        code = segments[-1].rpartition("_")[2] if segments and "_" in segments[-1] else ""
        return {_code(code)} if _REQ.fullmatch(code) else set()
    params = [v for k, v in parse_qsl(parts.query) if _ID_PARAM.fullmatch(k)]
    for text in segments + params:
        # Apple appends a location to the posting's number: "200676091-3810".
        if m := re.match(r"(\d{6,})(?=-|$)", text):
            out.add(m[1])
        elif _HEX.fullmatch(text):
            out.add(text.upper())
        elif _REQ.fullmatch(text):
            out.add(_code(text))
    return out


def _get(url: str) -> str:
    resp = requests.get(url, headers=AGENT, timeout=30)
    resp.raise_for_status()
    # Sitemaps are UTF-8; without a charset header requests assumes Latin-1.
    return resp.content.decode("utf-8", "replace")


def sitemap(url: str, get=_get) -> list[str]:
    """Posting URLs listed, English pages only, one per posting."""
    text = get(url)
    locs = [x.strip().replace("&amp;", "&") for x in re.findall(r"<loc>([^<]+)</loc>", text)]
    if "<sitemapindex" in text:
        english = [u for u in locs if not re.search(r"-(?!en\b)[a-z]{2}\.xml$|content", u)]
        locs = [x for u in english for x in sitemap(u, get)]
    one: dict[str, str] = {}
    for u in locs:
        if re.search(r"/(job|details)/", u):
            one.setdefault("|".join(sorted(_ids(u))) or u, u)
    return list(one.values())


def _slug(url: str) -> str:
    return re.sub(r"[-_/+]+", " ", unquote(urlsplit(url).path)).lower()


def _norm(title: str) -> str:
    return " ".join(re.findall(r"\w+", (title or "").lower()))


def page_facts(html: str) -> dict:
    """Title, country ("US" if any place is, "other", or "") and dates off a
    posting page. Sites restamp "datePosted", so "posted" is the earliest
    date a page gives; it may be a draft's, so "latest" is kept as well."""
    title = re.search(r"<title[^>]*>([^<]+)", html)
    codes = {c.strip().upper() for c in re.findall(
        r'addressCountry"\s*(?::|content=)\s*(?:\{[^}]*?"name"\s*:\s*)?"([^"]+)"', html)
        + re.findall(r"iso-country-(\w+)", html)} - {""}
    us = codes & {"US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA"}
    days = [_day(m[1]) for key in ("datePosted", "postedDate", "dateCreated", "postDateInGMT")
            if (m := re.search(key + r'\\?"\s*(?::|content=)\s*\\?"([^"\\]+)', html))]
    text = unescape(title.group(1)).strip() if title else ""
    # What follows a separator is the site's name or the rest of the title.
    cuts = [m.start() for m in re.finditer(r"\s+\|\s+|\s+Job Details\b|\s+- Jobs - ", text)]
    names = [text[:c] for c in cuts] + [text]
    return {"title": names[0], "names": names, "country": "US" if us else "other" if codes else "",
            "posted": min(filter(None, days), default=""), "latest": max(days, default="")}


def _day(posted: str) -> str:
    """YYYY-MM-DD off a page's date, in either form seen, or ""."""
    if re.match(r"\d{4}-\d\d-\d\d", posted):
        return posted[:10]
    try:
        return datetime.strptime(re.sub(r" \w+ (?=\d{4}$)", " ", posted),
                                 "%a %b %d %H:%M:%S %Y").strftime("%Y-%m-%d")
    except ValueError:
        return ""


# A remembered drop: "2026-12-05 | v:1a2b3c4d | Title, cut at 90 @ Company".
_MARK = re.compile(r"^\d{4}-\d\d-\d\d \| (?:v:\w+ \| )?")


def _spellings(names: list[str]) -> set[str]:
    """How the records may have a page's title: whole or cut at 90 characters,
    with or without the place some sites add ("... in Dallas, Texas")."""
    forms = [f for n in names for f in (n, re.sub(r" in [A-Z].*$", "", n))]
    return {_norm(f[:cut]) for f in forms for cut in (None, 90)} - {""}


def _known(name: str, rows: list[dict], seen: dict, screened: dict) -> tuple[dict, set]:
    """What became of the employer's postings, by posting id, and every title
    of theirs on record (some sources number a posting differently)."""
    key = company_key(name)
    ids: dict[str, str] = {}
    titles = set()
    for r in rows:
        if company_key(r["company"]) == key:
            titles.add(_norm(r["title"]))
            for i in _ids(r["url"]) | _ids(r.get("apply_url")):
                if r["outcome"] != "turned_away":
                    ids[i] = "stored"
                else:
                    ids.setdefault(i, r["path"])
    for r in seen.values():
        if company_key(r.get("company", "")) == key:
            titles.add(_norm(r.get("title")))
            ids.update(dict.fromkeys(_ids(r.get("url")) | _ids(r.get("apply_url")), "stored"))
    for mark in screened.values():      # dropped on an earlier run
        title, at, company = _MARK.sub("", str(mark)).rpartition(" @ ")
        if at and company_key(company) == key:
            titles.add(_norm(title))
    return ids, titles


def check(employer: dict, rows: list[dict], seen: dict, now: datetime, get=_get,
          deadline: float = float("inf"), pause: float = 0.3, screened: dict | None = None,
          troubled: str = "") -> dict:
    """Look up a sample of one employer's sitemap in this run's fetch and our
    records. Leads and the rest are sampled at random and counted apart."""
    name = employer["company"]
    out: dict = {"employer": name, "listed": 0, "troubled": troubled, "cut_short": False,
                 "foreign": 0, "country_unknown": 0, "unreadable": 0,
                 "leads": {}, "others": {}, "absent": []}
    listed = sitemap(employer["sitemap"], get)
    if not listed:
        raise ValueError("no postings in the sitemap")
    out["listed"] = len(listed)
    ids, titles = _known(name, rows, seen, screened or {})
    fresh = (now - timedelta(days=FRESH_DAYS)).strftime("%Y-%m-%d")
    # Drops from before 2026-11-22 were kept as a bare date, without a title.
    unnamed = max((m for m in map(str, (screened or {}).values()) if len(m) == 10), default="")
    rng = random.Random("C" + week(now) + name)
    leads = [u for u in listed if is_lead(_slug(u))]
    others = [u for u in listed if not is_lead(_slug(u))]
    out["listed_leads"] = len(leads)
    rng.shuffle(leads)
    rng.shuffle(others)
    n = max(PAGES_PER_EMPLOYER * 4 // 5, PAGES_PER_EMPLOYER - len(others))
    picked = [(u, "leads") for u in leads[:n]]
    picked += [(u, "others") for u in others[:PAGES_PER_EMPLOYER - len(picked)]]
    rng.shuffle(picked)     # so a check cut short is short of both
    pages = []
    for url, group in picked:
        if time.monotonic() > deadline:
            out["cut_short"] = True
            break
        try:
            facts = page_facts(get(url))
        except (requests.RequestException, ValueError, KeyError):
            facts = {"title": "", "names": []}
        time.sleep(pause)
        slug = _slug(url)
        words = set(_norm(re.sub(r" in [A-Z].*$", "", facts["title"])).split())
        # A closed posting often answers with a generic page ("Careers at X").
        if len(words & set(_norm(slug).split())) * 2 < len(words) or not words:
            out["unreadable"] += 1
            continue
        country = facts["country"] or ("US" if "united states" in slug else "")
        if country == "other":
            out["foreign"] += 1
            continue
        out["country_unknown"] += not country
        pages.append((url, group, facts, country))
    # Half the pages dated the same day: the site restamped those.
    days = Counter(f["posted"] for _, _, f, _ in pages if f["posted"]).most_common()
    dated = sum(n for _, n in days)
    restamp = days[0][0] if dated >= 8 and days[0][1] * 2 >= dated else ""
    out["restamped"] = restamp
    for url, group, facts, country in pages:
        state = next((ids[i] for i in sorted(_ids(url)) if i in ids), None)
        posted = facts["posted"] if facts["posted"] != restamp else ""
        if state is None and titles & _spellings(facts["names"]):
            state = "unclear"
        if state is None and facts["latest"] > fresh:
            state = "too new"           # or restamped; the next fetch may bring it
        if state is None and posted <= unnamed:
            state = "absent_old"        # or undated: may be one of the unnamed old drops
        state = state or "absent"
        out[group][state] = out[group].get(state, 0) + 1
        if state in ("absent", "absent_old"):
            out["absent"].append({"title": facts["title"], "url": url, "company": name,
                                  "posted": posted, "country": country, "state": state,
                                  "lead": group == "leads"})
    if not (out["leads"] or out["others"] or out["foreign"]):
        raise ValueError("no posting page could be read")
    return out


def _trouble(name: str, health: list[dict], workday: bool = False) -> str:
    """The worst of "failed", "empty" and "partial" among the employer's own
    sources this run: what one did not return may only be late. A block often
    shows as empty answers. A late Workday cache counts for `workday` ones.
    An employer with no source of its own is judged by its Indeed watch."""
    plain = lambda text: re.sub(r"\W", "", text).lower()
    key = plain(company_key(name))
    own = [s for s in health if not s["source"].startswith(health_mod.WATCH_PREFIX)
           and key in plain(s["source"])]
    if not own:
        own = [s for s in health if s["source"].startswith(health_mod.WATCH_PREFIX)
               and key in plain(s["source"].split(":", 1)[1])]
    own += [s for s in health if workday and s["source"].startswith("workday-cache")]
    found = {s.get("status") for s in own}
    return next((bad for bad in ("failed", "empty", "partial") if bad in found), "")


def _within(seconds: float, work):
    """work()'s result, or TimeoutError once `seconds` have passed, whatever
    it is waiting for: requests' timeout does not bound a slow download. The
    thread left behind only reads, and ends with the process."""
    box: dict = {}

    def run():
        try:
            box["result"] = work()
        except Exception as e:  # noqa: BLE001 — raised below, in the caller
            box["error"] = e

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if "error" in box:
        raise box["error"]
    if "result" not in box:
        raise TimeoutError(f"not finished after {seconds:.0f} s")
    return box["result"]


def discovery(config: dict, rows: list[dict], seen: dict, now: datetime, get=_get,
              screened: dict | None = None, health: list[dict] = ()) -> list[dict]:
    """This week's employers checked. One that fails is reported as such."""
    employers = config.get("coverage_sitemaps", [])
    if not employers:
        return []
    start = _weeks(now) * EMPLOYERS_PER_WEEK
    workday = {company_key(b.get("company", "")) for b in config.get("workday_boards", [])}
    picked = dict.fromkeys((start + i) % len(employers) for i in range(EMPLOYERS_PER_WEEK))
    out = []
    for i in picked:
        name = employers[i].get("company", "?")
        try:
            troubled = _trouble(name, health, company_key(name) in workday)
            out.append(_within(HARD_LIMIT_S, lambda: check(
                employers[i], rows, seen, now, get, time.monotonic() + TIME_LIMIT_S,
                screened=screened, troubled=troubled)))
        except Exception as e:  # noqa: BLE001 — a measurement never fails the run
            log.warning("Coverage check of %s failed: %s", name, e)
            out.append({"employer": name, "error": str(e)[:200]})
    return out


def draw_absent(checks: list[dict], size: int, now: datetime) -> list[dict]:
    pool = [a for c in checks if not c.get("troubled")
            for a in c.get("absent", [])]
    random.Random("C" + week(now)).shuffle(pool)
    leads, others = ([a for a in pool if a["lead"] is kind] for kind in (True, False))
    keep = min(1, len(others)) if size > 1 else 0       # one slot whatever the title says
    pool = leads[:size - keep] + others
    return [{"title": a["title"], "company": a["company"], "url": a["url"], "location": "",
             "_id": hashlib.sha1(a["url"].encode()).hexdigest()[:16], "_shown": f"C:{a['state']}"}
            for a in pool[:size]]


# ---- the week ----------------------------------------------------------------

def weekly(config: dict, seen: dict, rows: list[dict], now: datetime,
           screened: dict | None = None, health: list[dict] = ()) -> dict:
    """{"rejects": [...], "checks": [...], "absent": [...]}; never raises."""
    out: dict = {"rejects": [], "checks": [], "absent": []}
    try:
        out["rejects"] = draw_rejects(rows, config, int(config.get("eval_reject_size", 0)), now, seen)
        # Without the archive every listing would look uncollected.
        out["checks"] = discovery(config, rows, seen, now, screened=screened,
                                  health=health) if rows else []
        out["absent"] = draw_absent(out["checks"], int(config.get("eval_absent_size", 0)), now)
    except Exception as e:  # noqa: BLE001
        log.warning("Evaluation tracks B and C not drawn: %s", e)
    return out


def record(now: datetime, sample: list[dict], tracks: dict) -> None:
    """Keep what was shown and what the coverage check counted. Never fails
    the run: the digest is already out."""
    row = lambda r: {"id": r.get("_id"), "shown": r.get("_shown") or r.get("band"),
                     "title": r.get("title"), "company": r.get("company"), "url": r.get("url")}
    try:
        entries = json.loads(LOG.read_text()) if LOG.exists() else []
        entries = [e for e in entries if e["week"] != week(now)]
        entries.append({"week": week(now), "at": now.strftime("%Y-%m-%dT%H:%MZ"),
                        "shown": [row(r) for r in sample + tracks["rejects"] + tracks["absent"]],
                        "coverage": tracks["checks"]})
        LOG.parent.mkdir(parents=True, exist_ok=True)
        LOG.write_text(json.dumps(entries, indent=1) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("Evaluation log not written: %s", e)


def coverage_line(c: dict) -> str:
    if c.get("error"):
        return f"{c['employer']}: could not be checked this week"

    def counts(group: dict) -> str:
        stored, absent, old, unclear, late = (
            group.get(k, 0) for k in ("stored", "absent", "absent_old", "unclear", "too new"))
        total = sum(group.values())
        return (f"{total} looked up: {stored} stored, {total - stored - absent - old - unclear - late} filtered out, "
                f"{absent} not fetched" + (f", {old} not on record (old or undated, cause unknown)" if old else "")
                + (f", {unclear} unclear" if unclear else "")
                + (f", {late} posted too recently to tell" if late else ""))

    return (f"{c['employer']} ({c['listed']} listed). Relevant-looking titles, {counts(c['leads'])}. "
            f"Other titles, {counts(c['others'])}."
            + (f" {c['unreadable']} unreadable." if c["unreadable"] else "")
            + (" Cut short by the time limit." if c["cut_short"] else "")
            + (f" Its own source {TROUBLE[c['troubled']]} this "
               "run, so \"not fetched\" may only mean late." if c["troubled"] else ""))
