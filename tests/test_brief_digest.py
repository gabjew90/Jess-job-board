"""The brief daily digest and its weekly report (config "digest_brief",
owner, 2026-12-30)."""
import importlib
import json
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

from src import notify, state, triage

NOW = datetime(2027, 1, 6, 4, 0, tzinfo=timezone.utc)


def rec(title, band="possible", **kw):
    score = triage.BAND_SCORE.get(band)
    r = {"title": title, "company": kw.pop("company", title + " Co"), "url": f"https://x.test/{title}",
         "location": "Reno, NV", "source": "ashby", "band": band, "score": score, "rationale": f"why {title}",
         "seniority_match": True, "date_posted": "2027-01-05", "first_seen": "2027-01-06",
         "first_seen_at": "2027-01-06T03:00:00Z", **kw}
    return r if band else {k: v for k, v in r.items() if k not in ("band", "score")}


def failed(source, error="503", **kw):
    return {"source": source, "status": "failed", "error": error, "count": 0, "last_results": "2027-01-01", **kw}


def test_brief_holds_the_matches_and_little_else():
    recs = [rec("Top One", "top"), rec("Strong One", "strong"), rec("Weak One", "weak"),
            *(rec(f"Maybe {n}") for n in range(5))]
    picks = [recs[7], recs[4], recs[5]]
    body = notify.build_brief(recs, [failed("greenhouse:acme")], picks)
    assert "Top One" in body and "Strong One" in body and "Weak One" not in body
    order = [body.index(p["title"]) for p in picks]
    assert order == sorted(order) and "Maybe 0" not in body and "3 most relevant of 5" in body
    assert "greenhouse:acme" not in body, "one employer's board waits for the weekly report"
    assert "Open the full board" in body


def test_brief_possible_matches_go_by_relevance_not_date():
    old = rec("Fits", date_posted="2026-12-01", priority=True)
    recs = [rec(f"New {n}") for n in range(4)] + [old]
    assert notify.possible_rows(recs)[0]["title"] == "Fits"
    assert "Fits" in notify.build_brief(recs)


@pytest.mark.parametrize("health, says", [
    ([failed("microsoft")], "`microsoft` is down"),
    ([failed(f"workday:{n}") for n in "abcd"], "`workday` is down"),
])
def test_brief_names_outages_that_need_someone(health, says):
    assert says in notify.build_brief([rec("A")], health)


def test_brief_names_a_strategic_source_that_keeps_failing():
    c = {"source": "greenhouse:acme", "company": "Acme", "runs": 3, "since": "2027-01-04",
         "last_results": None, "error": "404"}
    assert "Acme" in notify.build_brief([rec("A")], [], chronic=[{**c, "strategic": True}])
    assert "Acme" not in notify.build_brief([rec("A")], [], chronic=[{**c, "strategic": False}])


def test_brief_title_names_the_first_pick(monkeypatch):
    sent = {}
    monkeypatch.setattr(notify, "_post", lambda t, b: sent.update(t=t, b=b) or True)
    recs = [rec("Newest"), rec("Best", date_posted="2026-12-20"), rec("Weak", "weak")]
    assert notify.post_brief(recs, [], [recs[1]])
    assert "Possible fit: Best at Best Co" in sent["t"]


def test_most_relevant_reads_numbers_and_refuses_a_bad_answer(monkeypatch, tmp_path):
    monkeypatch.setattr(triage, "PROFILE", tmp_path / "p.md")
    triage.PROFILE.write_text("storage {braces}")
    monkeypatch.setattr(triage, "available", lambda: True)
    recs, asked = [rec(f"R{n}") for n in range(5)], []

    def answer(text):
        monkeypatch.setattr(triage, "_run_claude", lambda prompt, model: asked.append(prompt) or text)
    answer('[{"job_id": 4}, {"job_id": "2"}, {"job_id": 1}]')
    assert [r["title"] for r in triage.most_relevant(recs, 3)] == ["R3", "R1", "R0"]
    assert "4 | R3 | R3 Co" in asked[0]
    for bad in ('[{"job_id": 9}, {"job_id": 2}, {"job_id": 2}]', "none of them", '[{"job_id": "x"}]'):
        answer(bad)
        assert triage.most_relevant(recs, 3) == []
    asked.clear()
    assert triage.most_relevant(recs[:3], 3) == [] and not asked, "three or fewer need no call"


@pytest.fixture
def run(monkeypatch, tmp_path):
    """main() on a saved state, with no fetch and no model; returns the posts."""
    for name in ("jobspy", "pandas"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(scrape_jobs=None))
    main = importlib.import_module("src.main")
    for d in ("state", "data", "docs"):
        (tmp_path / d).mkdir()
    (tmp_path / "profile.md").write_text("")
    monkeypatch.chdir(tmp_path)

    class Clock(datetime):
        at = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.at
    monkeypatch.setattr(main, "datetime", Clock)
    for m in (main.jobspy_source, main.hyperscalers, main.ats_boards, main.successfactors,
              main.career_sites, main.workday):
        monkeypatch.setattr(m, "fetch", lambda c: [])
    monkeypatch.setattr(main.successfactors, "backfill_pay", lambda *a: 0)
    monkeypatch.setattr(main.expiry, "sweep", lambda *a: [])
    monkeypatch.setattr(main.triage, "available", lambda: False)
    monkeypatch.setattr(main.triage, "score", lambda *a: {})
    monkeypatch.setattr(main.descriptions, "fetch", lambda r: {})
    monkeypatch.setattr(main.feedback, "load", lambda a: {"hide": [], "verdicts": [], "text": ""})
    monkeypatch.setattr(main.health, "summary", lambda: [])

    def go(records=None, at=NOW, found=(), posts_ok=True, digest=None):
        Clock.at = at
        (tmp_path / "config.json").write_text(json.dumps({
            "title_keywords": [], "description_keywords": [], "title_exclusions": [],
            "priority_topics": [], "search_terms": [], "digest_brief": True}))
        if records is not None:
            state.save({str(n): r for n, r in enumerate(records)})
        if digest is not None:
            state.DIGEST_FILE.write_text(json.dumps(digest))
        monkeypatch.setattr(main.discovery, "run", lambda *a: (
            [{"company": c, "provider": "ashby", "kind": "ats_boards", "board": "x",
              "entry": {"provider": "ashby", "board": "x", "company": c}} for c in found], []))
        posts = []
        monkeypatch.setattr(main.notify, "_post", lambda t, b: posts.append((t, b)) or posts_ok)
        main.main()
        return posts
    return go


LAST = {"last_posted_at": "2027-01-05T04:00:00Z", "weekly": "2027-W01"}


def test_quiet_day_sends_nothing_and_keeps_the_window_open(run):
    assert run([rec("W", "weak")], digest=LAST) == []
    assert state.last_digest() == LAST["last_posted_at"]
    seen = state.load()
    seen["9"] = rec("Next", "strong", first_seen_at="2027-01-07T03:00:00Z")
    state.save(seen)
    [(title, body)] = run(at=NOW + timedelta(days=1))
    assert "Next" in title and "Next" in body


def test_closures_and_findings_wait_for_the_weekly_report(run):
    gone = rec("Gone", "strong", active=False, closed="2027-01-05", first_seen_at="2026-12-01T00:00:00Z")
    [(_, daily)] = run([rec("A"), rec("B"), rec("C"), rec("D"), gone], found=["Newco"], digest=LAST)
    assert "Gone" not in daily and "Newco" not in daily
    shown = {t for t in "ABCD" if f"[{t}]" in daily}
    assert len(shown) == 3
    week_later = NOW + timedelta(days=6)   # the next ISO week
    seen = state.load()
    seen["9"] = rec("E", first_seen_at="2027-01-12T03:00:00Z")
    state.save(seen)
    posts = run(at=week_later)
    assert len(posts) == 2
    report_title, report = posts[1]
    assert report_title.startswith("🗓️ Weekly report: 1 other possible match,")
    left = ({"A", "B", "C", "D"} - shown).pop()
    assert f"[{left}]" in report and not any(f"[{t}]" in report for t in shown | {"E"})
    assert "Gone" in report and "Newco" in report
    assert state.load()["4"]["closed_notified"] == "2027-01-05"
    assert state.last_weekly_at() and not state.hold(discovered=[], unresolved=[])["discovered"]
    assert run(at=week_later + timedelta(days=1)) == [], "nothing is reported twice"


def test_a_report_that_failed_to_post_is_sent_by_the_next_run(run):
    run([rec("W", "weak")], found=["Newco"], posts_ok=False, digest={**LAST, "weekly": "2026-W53"})
    assert state.last_weekly() == "2026-W53"
    [(title, body)] = run(at=NOW + timedelta(days=1))
    assert title.startswith("🗓️") and "Newco" in body


def test_a_late_rated_match_reaches_the_report(run):
    """Unrated on the report's day, possible the day after, never a pick."""
    run([rec("Late", None)], digest={**LAST, "weekly": "2026-W53"})
    seen = state.load()
    seen["0"].update(band="possible", score=55)
    seen.update({t: rec(t, priority=True, first_seen_at="2027-01-07T03:00:00Z") for t in "ABC"})
    state.save(seen)
    [(_, daily)] = run(at=NOW + timedelta(days=1))
    assert "[Late]" not in daily
    assert "[Late]" in run(at=NOW + timedelta(days=6))[-1][1]


def test_copies_of_a_named_role_are_not_in_the_report(run):
    pair = [rec(f"Project Manager ({x})", company="QTS", url=f"https://x.test/{x}") for x in ("Design", "Build")]
    [(_, daily)] = run(pair, digest=LAST)
    assert "2 postings" in daily
    assert not any(r.get("report_due") for r in state.load().values())


def test_a_broken_report_does_not_cost_the_digest(run, monkeypatch):
    main = importlib.import_module("src.main")
    monkeypatch.setattr(main, "weekly_checks", lambda *a: 1 / 0)
    assert len(run([rec("A")], digest={**LAST, "weekly": "2026-W53"})) == 1
    assert state.last_digest() == "2027-01-06T04:00:00Z" and state.last_weekly() == "2026-W53"


def test_report_fits_an_issue(monkeypatch):
    sent = {}
    monkeypatch.setattr(notify, "_post", lambda t, b: sent.update(b=b) or True)
    long = [rec(f"Role {n}", url="https://x.test/" + "y" * 1500 + str(n)) for n in range(80)]
    assert notify.post_issue(long, report=True)
    assert len(sent["b"]) < notify.MAX_BODY and "55 more on the board" in sent["b"]
