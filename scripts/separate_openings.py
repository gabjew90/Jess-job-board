"""One-time repair (2026-12-17): give each tracked record back its own posting.

Until then a posting with the title of a tracked one was folded into that
record and left its link there, so a record could carry the rating of one
opening, the link of another, and close when the other one did. The postings
themselves are separate from now on (util.Opening); this puts right what
was stored. The posting a record was made from is in the git history of
data/latest_run.json.

- A record whose own opening is still listed, or may be, gets its title,
  place and link back. If the market closed it, its employer's own listing
  may open it again once (state._reopen).
- An open record whose link is dead because the employer posted the job
  again under a new id is handed to the new posting in the same way.
- The opening such an open record linked to becomes a record of its own.
- An open record whose own opening is gone while the one it links to is
  live is handed to that one: same record, so nothing is announced twice,
  without the old rating, to be scored on its own text.

Run from a clone's root: python scripts/separate_openings.py [--write]
"""
import json
import logging
import subprocess
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import expiry, state as state_mod          # noqa: E402
from src.models import Job                           # noqa: E402
from src.sources import ats_boards, career_sites, successfactors, workday  # noqa: E402
from src.util import Opening, posting_key, twin_key            # noqa: E402

RATING = ("band", "score", "rationale", "seniority_match", "scoring_fingerprint", "pay_capped",
          "rescore", "spotlight")
OWNED = ("applied", "owner_closed", "hidden", "verdicts_applied")


def _next_day(day: str) -> str:
    try:
        return (date.fromisoformat(day[:10]) + timedelta(days=1)).isoformat()
    except ValueError:
        return ""


def births(wanted: set[str]) -> dict[str, dict]:
    """{job_id: the posting each record was made from}."""
    git = lambda *a: subprocess.run(["git", *a], capture_output=True, check=True).stdout  # noqa: E731
    out: dict[str, dict] = {}
    for commit in git("log", "--reverse", "--format=%h", "--", "data/latest_run.json").decode().split():
        try:
            jobs = json.loads(git("show", f"{commit}:data/latest_run.json"))
        except ValueError:
            continue
        for j in jobs:
            if j.get("job_id") in wanted:
                if j.get("source") == "microsoft" and j.get("url", "").startswith("/"):
                    j["url"] = "https://apply.careers.microsoft.com" + j["url"]   # as stored in 2026-08
                out.setdefault(j["job_id"], j)
    return out


def listed(config: dict) -> list[Job]:
    """What may be asked from a laptop without spending a search budget: not
    Microsoft, not Indeed, and Workday from the published cache."""
    return (ats_boards.fetch(config) + workday.fetch(config)
            + successfactors.fetch(config) + career_sites.fetch(config))


def repair(seen: dict, born: dict[str, dict], raw: list[Job], alive) -> list[tuple[str, str, dict]]:
    """Put the records right in place. `alive(record, url, title)` is True,
    False or None. Returns (what was done, key, the record before)."""
    by_id: dict[tuple, Job] = {}
    requisition = lambda key: by_id[key].requisition if key in by_id else ""  # noqa: E731
    for j in raw:
        if key := posting_key(j.url):
            by_id.setdefault(key, j)

    def moved(jid: str, rec: dict) -> tuple | None:
        """(its own opening, the one its link names) when they differ."""
        own, now = posting_key((born.get(jid) or {}).get("url", "")), posting_key(rec.get("url", ""))
        if not own or not now or own == now or own[0] != now[0] or "indeed" in own[0]:
            return None
        if requisition(own) and requisition(own) == requisition(now):
            return None   # one requisition, posted city by city
        return own, now

    # Records can hold each other's links, so an opening belongs to the
    # record made from it, whatever the links say now.
    owner: dict[tuple, str] = {}
    for jid, rec in sorted(seen.items(), key=lambda kv: not kv[1].get("active", True)):
        pair = moved(jid, rec)
        if key := pair[0] if pair else posting_key(rec.get("url", "")):
            owner.setdefault(key, jid)
    reposts: dict[tuple, list[Job]] = {}
    for j in raw:
        if j.source in expiry.ATS_PROVIDERS and posting_key(j.url):
            reposts.setdefault((j.source, twin_key(j.company, j.title, j.location)), []).append(j)
    done, announced = [], {}

    def hand_over(jid: str, rec: dict, key: tuple, other: Job | None) -> None:
        before = dict(rec)
        owner[key] = jid
        for k in RATING:
            rec.pop(k, None)
        if other:
            rec.update(title=other.title, location=other.location, url=other.url, source=other.source, pay=other.pay,
                       date_posted=other.date_posted, work_mode=other.work_mode,
                       work_mode_by="fetch" if other.work_mode else "")
        else:
            place = (rec.get("locations") or [rec.get("location", "")])[-1]
            rec.update(location=place, pay="", date_posted="", work_mode="", work_mode_by="")
        rec["locations"] = [rec["location"]]
        if before.get("band") not in ("top", "strong"):
            rec["digest_unrated"] = True   # announced if it turns out to be one

    def tidy(rec: dict) -> None:
        """Drop what described the other opening."""
        rec.pop("requisition", None)
        if not rec.get("apply_url_own"):
            rec["apply_url"] = ""
        elif Opening.of({**rec, "url": ""}).differs(Opening.of({**rec, "apply_url": ""})):
            rec.update(apply_url="", apply_url_own=False)
        rec.pop("missing_since", None)
        rec.pop("missing_source", None)

    for jid, rec in seen.items():
        birth, pair = born.get(jid), moved(jid, rec)
        if not pair:
            # The employer posted the job again under a new id. The record
            # stayed open for the new posting but kept the dead link.
            key = posting_key(rec.get("url", ""))
            if (rec.get("active", True) and key and key not in by_id and not any(rec.get(k) for k in OWNED)
                    and rec.get("source") in expiry.ATS_PROVIDERS and alive(rec, rec["url"], rec["title"]) is False):
                again = next((j for j in reposts.get((rec["source"], twin_key(
                    rec["company"], rec["title"], rec.get("location", ""))), ())
                    if posting_key(j.url) not in owner), None)
                if again:
                    before = dict(rec)
                    hand_over(jid, rec, posting_key(again.url), again)
                    tidy(rec)
                    done.append(("posted again", jid, before))
            continue
        own, now = pair
        double = owner.get(own) != jid   # another record stands for its opening
        before = dict(rec)
        active = rec.get("active", True)
        job, other = by_id.get(own), by_id.get(now)
        is_open = False if double and active else True if job else alive(
            {**rec, "source": birth["source"]}, birth["url"], birth["title"]) if active else None
        if (active and is_open is False and now not in owner and not any(rec.get(k) for k in OWNED)
                and (other or alive(rec, rec["url"], rec.get("title", "")))):
            hand_over(jid, rec, now, other)
            what = "handed over"
        elif double and active:
            done.append(("left: another record has its opening", jid, before))
            continue
        else:
            title = job.title if job else birth["title"]
            rec.update(title=title, url=job.url if job else birth["url"],
                       source=job.source if job else birth["source"],
                       location=job.location if job else birth["location"])
            rec["locations"] = [rec["location"]]
            theirs = {j.pay for j in raw if j.company == rec.get("company") and posting_key(j.url) == now}
            if pay := (job.pay if job else birth.get("pay")):
                rec["pay"] = pay
            elif rec.get("pay") in theirs:
                rec["pay"] = ""
            if date := (job.date_posted if job else birth.get("date_posted")):
                rec["date_posted"] = date
            # Rated when it was found, so on its own text; a later rating
            # looked the text up under the name it had by then.
            rated = str((rec.get("scoring_fingerprint") or {}).get("at", ""))[:10]
            renamed = " ".join(before.get("title", "").lower().split()) != " ".join(title.lower().split())
            if renamed and rated > _next_day(rec.get("first_seen", "")):
                rec["rescore"] = "may have been scored as another opening"
            if state_mod._market_closed(rec) and not double:
                rec["relinked"] = state_mod._today()
            what = "open, own link back" if active else "closed, own link back"
            if active and other and now not in owner and before.get("band") in ("top", "strong", "possible"):
                announced[now] = (other, before)
        tidy(rec)
        done.append((what, jid, before))
    # The board and the digests already showed these links, under the other
    # opening's title. They become roles of their own, to be scored, without
    # a second notice unless they turn out better than what was shown.
    for key, (job, before) in announced.items():
        if key in owner:
            continue
        job.key = ""
        state_mod.assign_keys([job], seen)
        if not state_mod.split_new([job], seen):
            continue
        owner[key] = job.job_id
        rec = seen[job.job_id]
        rec.update(first_seen=before["first_seen"],
                   first_seen_at=before.get("first_seen_at") or before["first_seen"] + "T00:00:00Z")
        if before["band"] == "possible":
            rec["digest_unrated"] = True
        done.append(("separated", job.job_id, before))
    return done


def probe(raw: list[Job]):
    boards = {(j.source, j.company) for j in raw}
    known: dict[str, bool | None] = {}

    def alive(rec: dict, url: str, title: str) -> bool | None:
        source = rec.get("source", "")
        if source in expiry.ATS_PROVIDERS:
            # The board is a full list: not on it means gone, if it answered.
            return False if (source, rec.get("company")) in boards else None
        if source == "microsoft" or source not in expiry.PROBES:
            return None
        if url not in known:
            known[url] = expiry.PROBES[source]({"url": url, "title": title})
        return known[url]
    return alive


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    config = json.loads(Path("config.json").read_text(encoding="utf-8"))
    seen = state_mod.load()
    raw = listed(config)
    done = repair(seen, births(set(seen)), raw, probe(raw))
    for what, jid, before in done:
        rec = seen[jid]
        if before.get("active", True):
            print(f"{what} | {before.get('band')} | {rec['company']} | {before['title']} -> {rec['title']}"
                  f" | {rec['location']} | {rec['url']}")
    print(Counter(what for what, *_ in done))
    if "--write" in sys.argv:
        state_mod.save(seen)


if __name__ == "__main__":
    main()
