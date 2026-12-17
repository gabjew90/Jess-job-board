"""Model-free tests for telling openings apart by the employer's own ids.

Run: python -m pytest -q tests
"""
import importlib
import sys
import types
from pathlib import Path

import pytest

from src import expiry, feedback, state
from src.models import Job
from src.util import Opening, posting_key

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import separate_openings  # noqa: E402

NTT = "https://nttglobaldatacenters.wd501.myworkdayjobs.com/en-US/External/job/"
QTS = "https://qtsdatacenters.wd5.myworkdayjobs.com/en-US/qts/job/"
MS = "https://apply.careers.microsoft.com/careers/job/"


def job(title, url, location="Austin, TX", company="Acme", source="workday", **kw):
    return Job(title=title, company=company, location=location, url=url, source=source, **kw)


def run(jobs, seen):
    state.assign_keys(jobs, seen)
    return state.split_new(jobs, seen)


def scored(seen, key, band="possible", **kw):
    seen[key].update(band=band, score=55, first_seen="2026-11-01", **kw)
    return seen[key]


@pytest.mark.parametrize("url,key", [
    (QTS + "Denver/Dev-PM_R2026-2611-1", ("code-R", "R2026-2611")),
    (QTS + "Denver/Dev-PM_R2026-2611/apply/autofill", ("code-R", "R2026-2611")),
    ("https://careers.qtsdatacenters.com/us/en/job/R2026-2611", ("code-R", "R2026-2611")),
    ("https://a.wd1.myworkdayjobs.com/x/job/US/T_R2026-15", ("code-R", "R2026-15")),
    ("https://a.wd1.myworkdayjobs.com/x/job/US/T_10001276-1", ("a.wd1.myworkdayjobs.com", "10001276")),
    ("https://equinix.wd1.myworkdayjobs.com/External/job/SG/E_JR-165051", ("code-JR", "JR-165051")),
    ("https://careers.equinix.com/director/job/JR-165051", ("code-JR", "JR-165051")),
    ("https://www.amazon.jobs/en/jobs/10590624/sr-manager", ("www.amazon.jobs", "10590624")),
    ("https://job-boards.greenhouse.io/acme/jobs/4484532009", ("greenhouse", "4484532009")),
    ("https://www.switch.com/careers/?gh_jid=4484532009", ("greenhouse", "4484532009")),
    ("https://jobs.ashbyhq.com/acme/ae065199-655b-492d-8038-ad256e6df6f2",
     ("jobs.ashbyhq.com", "ae065199-655b-492d-8038-ad256e6df6f2")),
    ("https://acme.breezy.hr/p/ae5736e5a901-director", ("acme.breezy.hr", "ae5736e5a901")),
    ("https://workforcenow.adp.com/x/recruitment.html?cid=a&jobId=9201878551101_5",
     ("workforcenow.adp.com/item", "9201878551101")),
    ("https://workforcenow.adp.com/x/recruitment.html?cid=a&jobId=568025", ("workforcenow.adp.com", "568025")),
    ("https://grnh.se/po9bl01o1us", None), ("", None),
])
def test_posting_key(url, key):
    assert posting_key(url) == key


def test_ntt_frankfurt_and_tokyo_are_two_roles():
    a = job("Senior Director - Construction", NTT + "Frankfurt-Germany/FRA6-Campus-Director_JR101006", "Frankfurt")
    b = job("Senior Director, Construction", NTT + "Tokyo-Japan/Senior-Director--Construction_JR102256", "Tokyo")
    seen = {}
    assert run([a, b], seen) == [a, b]
    assert [(r["title"], r["url"], r["locations"]) for r in seen.values()] == [
        (a.title, a.url, ["Frankfurt"]), (b.title, b.url, ["Tokyo"])]
    assert run([b, a], seen) == [], "known the next day, in any order"


def test_qts_roles_with_one_forty_character_title_stay_apart():
    title = "Development Project Manager (Data Center Construction {})"
    jobs = [job(title.format(x), f"{QTS}{x}/Dev_R2026-2{n}00-1", x) for n, x in enumerate(("OFCIR", "MEPR", "York"))]
    seen = {}
    assert len(run(jobs, seen)) == 3
    assert {r["title"]: r["url"] for r in seen.values()} == {j.title: j.url for j in jobs}


def test_a_new_microsoft_posting_is_not_hidden_by_a_closed_one():
    old = job("Senior Energy Markets PM", MS + "1970393557027321", source="microsoft")
    seen = {}
    run([old], seen)
    rec = scored(seen, old.job_id, active=False, closed="2026-11-28")
    again = job(old.title, MS + "1970393557027315", source="microsoft")   # same words, same place
    assert run([again], seen) == [again]
    assert again.job_id != old.job_id and seen[again.job_id]["url"] == again.url and "band" not in seen[again.job_id]
    assert rec["active"] is False and rec["url"] == old.url
    assert run([job(old.title, old.url, source="microsoft")], seen) == [] and rec["active"] is False, \
        "a search source still cannot reopen its own closed posting"


def test_one_requisition_stays_one_role():
    """Across an employer's two sites, Workday's repost suffix, Indeed, and
    Greenhouse's city-by-city posts."""
    first = job("Pre-Development PM", QTS + "Denver/Pre_R2026-2611", "Denver, CO")
    seen = {}
    run([first], seen)
    rec = scored(seen, first.job_id)
    copies = [job("Pre-Development PM", QTS + "Ashburn/Pre_R2026-2611-1", "Ashburn, VA"),
              job("Pre Development Program Manager", "https://careers.qtsdatacenters.com/us/en/job/R2026-2611",
                  "Ashburn, VA", source="phenom"),
              job("Pre-Development PM", "https://www.indeed.com/viewjob?jk=1a2b3c4d5e6f", "Denver, CO", source="indeed"),
              job("Pre-Dev Manager", "https://www.indeed.com/viewjob?jk=aaaaaaaaaaaa", "Reno, NV", source="indeed",
                  apply_url=QTS + "Denver/Pre_R2026-2611?source=Indeed")]
    assert run([first] + copies, seen) == [] and len(seen) == 1
    assert rec["title"] == first.title and rec["url"] == first.url, "other copies change neither"
    posts = [job("Buyer", f"https://job-boards.greenhouse.io/acme/jobs/{i}", c, source="greenhouse",
                 requisition="greenhouse-job:77") for i, c in ((1001, "Reno"), (1002, "Waco"))]
    other = job("Buyer", "https://job-boards.greenhouse.io/acme/jobs/1003", "Reno", source="greenhouse",
                requisition="greenhouse-job:78")
    assert run(posts + [other], seen) == [posts[0], other]
    assert run(posts[1:] + [other], seen) == [] and seen[posts[0].job_id]["url"] == posts[1].url, \
        "the record follows its requisition to the post still listed"
    shared = job("Welder", "https://job-boards.greenhouse.io/acme/jobs/1004", source="greenhouse",
                 requisition="greenhouse-job:77")
    assert run([shared], seen) == [shared], "one requisition, another title: another job"


def test_a_record_from_before_requisitions_learns_its_own_first():
    posts = [job("Buyer", f"https://job-boards.greenhouse.io/acme/jobs/{i}", c, source="greenhouse",
                 requisition="greenhouse-job:77") for i, c in ((1001, "Reno"), (1002, "Waco"))]
    seen = {}
    run([job("Buyer", posts[0].url, "Reno", source="greenhouse")], seen)
    assert run(posts[::-1], seen) == []


def test_indeed_copies_without_an_employer_id_still_collapse():
    copies = [job("Energy Manager", f"https://www.indeed.com/viewjob?jk=aaaaaaaaaaa{i}", c, source="indeed")
              for i, c in enumerate(("Reno, NV", "Waco, TX"))]
    seen = {}
    assert run(copies, seen) == copies[:1]
    here, there = (job("Energy Manager", f"{QTS}x/E_R{n}000", c) for n, c in ((3, "Waco, TX"), (4, "Reno, NV")))
    assert run([here, there], seen) == [here], "the opening in the record's own city takes it"
    assert seen[copies[0].job_id]["url"] == there.url


def test_an_indeed_copy_found_the_same_day_takes_its_own_citys_opening():
    copy = job("Energy Manager", "https://www.indeed.com/viewjob?jk=1a2b3c4d5e6f", "Reno, NV", source="indeed")
    waco, reno = job("Energy Manager", QTS + "x/E_R3000", "Waco, TX"), job("Energy Manager", QTS + "x/E_R4000", "Reno, NV, USA")
    seen = {}
    assert run([copy, waco, reno], seen) == [copy, waco]
    assert seen[copy.job_id]["url"] == reno.url and seen[waco.job_id]["url"] == waco.url


def test_three_postings_in_the_same_words_get_the_screens_attention_each():
    words = ("Energy Manager", "Reno, NV")
    copy = job(words[0], "https://www.indeed.com/viewjob?jk=1a2b3c4d5e6f", words[1], source="indeed")
    a, b = (job(words[0], f"{QTS}x/E_R{n}000", words[1]) for n in (3, 4))
    state.assign_keys([copy, a, b], {})
    assert copy.job_id == a.job_id != b.job_id


def test_a_renamed_posting_is_renamed_even_into_anothers_words():
    a, b = job("Energy Manager", QTS + "x/E_R3000"), job("Program Manager", QTS + "x/E_R4000")
    seen = {}
    run([a, b], seen)
    renamed = job("Energy Manager", b.url)
    assert run([a, renamed], seen) == [] and seen[b.job_id]["title"] == "Energy Manager"


def test_a_search_page_keeps_both_of_two_like_openings(monkeypatch):
    from src.sources import workday
    rows = [{"title": "Energy Manager", "externalPath": f"/job/x/E_R{n}000", "locationsText": "2 Locations"}
            for n in (3, 4)]
    reply = types.SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                  json=lambda: {"jobPostings": rows, "total": 2})
    monkeypatch.setattr(workday.requests, "post", lambda *a, **k: reply)
    monkeypatch.setattr(workday.time, "sleep", lambda s: None)
    board = {"tenant": "t", "host": "t.wd1.myworkdayjobs.com", "site": "S", "company": "T"}
    got = workday.fetch_direct({"workday_boards": [board], "search_terms": ["a", "b"]})
    assert sorted(j.url[-5:] for j in got) == ["R3000", "R4000"]


def test_a_digest_row_links_every_posting_of_a_role():
    from src import notify
    recs = [{"title": f"Buyer ({c})", "company": "Acme", "location": c, "url": f"https://x/{c}", "band": b, "score": 75,
             "first_seen": "2026-12-16"} for c, b in (("Reno", "strong"), ("Waco", "strong"), ("Ames", "possible"))]
    text = notify.build_digest(recs)
    assert "**2** strong" in text and text.count("| Acme |") == 1
    assert "2 postings: " in text and all(f"(https://x/{c})" in text for c in ("Reno", "Waco", "Ames"))


def test_a_listed_namesake_does_not_keep_a_filled_role_open(monkeypatch):
    monkeypatch.setattr(expiry, "_board_counts", lambda rec, boards: 5)
    url = "https://job-boards.greenhouse.io/acme/jobs/{}"
    gone, unknown = job("Buyer", url.format(1001), source="greenhouse"), job("Planner", "https://acme.com/x", source="greenhouse")
    seen = {}
    run([gone, unknown], seen)
    raw = [job("Buyer", url.format(1002), source="greenhouse"), job("Planner", url.format(1003), source="greenhouse")]
    state.assign_keys(raw, seen)
    assert list(expiry._missing_from_boards(seen, raw, {})) == [gone.job_id]


def test_a_live_posting_is_not_hidden_by_a_closed_copy_of_its_title():
    copy = job("Project Engineer", "https://www.indeed.com/viewjob?jk=1a2b3c4d5e6f", source="indeed")
    live = job("Project Engineer", QTS + "x/PE_R3000", "Reno, NV")
    seen = {}
    run([copy], seen)
    rec = scored(seen, copy.job_id, active=False, closed=state._today())
    assert run([live], seen) == [], "closed this very run: the same role, still settling"
    rec.update(url=copy.url, source="indeed", closed="2026-11-28")
    assert run([live], seen) == [live] and not rec["active"]
    assert run([live], seen) == []
    rec.update(url=copy.url, source="indeed", closed="2026-11-28")
    same_place = job("Project Engineer", QTS + "x/PE_R5000")
    assert run([same_place], seen) == [same_place] and same_place.job_id != copy.job_id


def test_an_application_does_not_mark_another_opening(tmp_path):
    log = tmp_path / "log.md"
    log.write_text(f"| 2026-12-14 | Acme | Buyer | {QTS}x/Buyer_R3000 | Submitted |\n")
    rec = lambda url, **kw: {"title": "Buyer", "company": "Acme", "url": url, **kw}  # noqa: E731
    seen = {"its own": rec(QTS + "y/Buyer_R3000-1"), "other": rec(QTS + "x/Buyer_R4000"),
            "indeed": rec("https://www.indeed.com/viewjob?jk=1a2b3c4d5e6f")}
    feedback.apply_log(seen, log)
    assert [k for k, r in seen.items() if r.get("applied")] == ["its own", "indeed"]


def test_a_verdict_stays_with_its_postings():
    seen = {"b": {"title": "Buyer", "company": "Acme", "band": "strong", "score": 75}}
    verdict = {"issue": 1, "job_ids": ["a"], "job_id": "a", "target": "Buyer @ Acme", "direction": "lower", "reason": ""}
    assert feedback.apply_verdicts(seen, [verdict]) == 0 and seen["b"]["band"] == "strong"


def test_each_role_is_scored_on_its_own_text(monkeypatch, tmp_path):
    """Two openings in the same words and place, through the whole run."""
    for name in ("jobspy", "pandas"):   # not installed in CI
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(scrape_jobs=None))
    main = importlib.import_module("src.main")
    for d in ("state", "data", "docs"):
        (tmp_path / d).mkdir()
    (tmp_path / "config.json").write_text(
        '{"title_keywords": ["energy"], "description_keywords": [], "title_exclusions": [],'
        ' "priority_topics": [], "search_terms": []}')
    (tmp_path / "profile.md").write_text("")
    monkeypatch.chdir(tmp_path)
    jobs = lambda: [job("Energy Manager", f"{QTS}x/E_R{n}000", description=f"text {n}") for n in (3, 4)]  # noqa: E731
    for m in (main.jobspy_source, main.hyperscalers, main.ats_boards, main.successfactors, main.career_sites):
        monkeypatch.setattr(m, "fetch", lambda c: [])
    monkeypatch.setattr(main.workday, "fetch", lambda c: jobs())
    monkeypatch.setattr(main.successfactors, "backfill_pay", lambda *a: 0)
    monkeypatch.setattr(main.screen, "judge", lambda js: {j.job_id: True for j in js})
    monkeypatch.setattr(main.expiry, "sweep", lambda *a: [])
    monkeypatch.setattr(main.discovery, "run", lambda *a: ([], []))
    monkeypatch.setattr(main.feedback, "load", lambda a: {"hide": [], "verdicts": [], "text": ""})
    monkeypatch.setattr(main.notify, "post_issue", lambda *a, **k: False)
    bands = {"text 3": ("strong", 75), "text 4": ("possible", 55)}
    asked = []

    def score(js, text):
        asked.append([j.description for j in js])
        return {j.job_id: dict(zip(("band", "score"), bands[j.description]), rationale=j.description,
                               seniority_match=True) for j in js}
    monkeypatch.setattr(main.triage, "score", score)
    main.main()
    seen = state.load()
    assert {r["url"][-5:]: (r["band"], r["rationale"]) for r in seen.values()} == {
        "R3000": ("strong", "text 3"), "R4000": ("possible", "text 4")}
    for r in seen.values():
        r["rescore"] = "again"
    state.save(seen)
    main.main()
    assert asked == [["text 3", "text 4"]] * 2
    assert {r["url"][-5:]: r["rationale"] for r in state.load().values()} == {"R3000": "text 3", "R4000": "text 4"}


def test_repair_gives_each_record_its_own_posting_back():
    a, b, c, d = (job("Energy Manager", f"{QTS}x/E_R{n}000", f"City {n}") for n in (3, 4, 5, 6))
    rec = lambda j, link, **kw: {"title": j.title, "company": j.company, "location": j.location, "source": "phenom",  # noqa: E731
                                 "url": link.url, "locations": [j.location, link.location], "band": "top", "score": 90,
                                 "first_seen": "2026-11-01", **kw}
    seen = {"own is live": rec(a, b), "own is gone": rec(c, d),
            "closed": rec(job("Old", QTS + "x/O_R7000", "Reno"), job("Old", QTS + "x/O_R8000"), active=False,
                          closed="2026-11-28"),
            "fine": rec(job("Fine", QTS + "x/F_R9000"), job("Fine", QTS + "x/F_R9000-1"))}
    born = {"own is live": vars(a), "own is gone": vars(c), "fine": vars(job("Fine", QTS + "x/F_R9000")),
            "closed": vars(job("Old", QTS + "x/O_R7000", "Reno"))}
    done = separate_openings.repair(seen, born, [a, b, d], lambda r, url, title: False)
    assert [(w, k) for w, k, _ in done] == [("open, own link back", "own is live"), ("handed over", "own is gone"),
                                            ("closed, own link back", "closed"), ("separated", b.job_id)]
    kept, handed, closed = (seen[k] for k in ("own is live", "own is gone", "closed"))
    assert (kept["url"], kept["locations"], kept["band"]) == (a.url, ["City 3"], "top")
    assert kept["source"] == handed["source"] == closed["source"] == "workday", "the site its link is on"
    assert (handed["url"], handed["location"]) == (d.url, "City 6") and "band" not in handed and "digest_unrated" not in handed
    assert "band" not in seen[b.job_id] and seen[b.job_id]["first_seen"] == "2026-11-01", "scored, not announced"
    assert run([a, b, d], seen) == []
    assert closed["active"] is False
    assert run([job("Old", QTS + "x/O_R7000", "Reno")], seen) == [] and closed["active"] and "relinked" not in closed
    closed.update(active=False, closed="2026-12-01")
    run([job("Old", QTS + "x/O_R7000", "Reno")], seen)
    assert closed["active"] is False, "once only"


def test_repair_untangles_records_that_hold_each_others_links():
    a, b = (job("Energy Manager", f"{QTS}x/E_R{n}000", f"City {n}") for n in (3, 4))
    rec = lambda j, link: {"title": j.title, "company": j.company, "location": j.location, "source": "workday",  # noqa: E731
                           "url": link.url, "band": "weak", "first_seen": "2026-11-01"}
    seen = {"a": rec(a, b), "b": rec(b, a)}
    separate_openings.repair(seen, {"a": vars(a), "b": vars(b)}, [a, b], lambda *x: False)
    assert (seen["a"]["url"], seen["b"]["url"], len(seen)) == (a.url, b.url, 2)


def test_repair_moves_a_dead_link_to_the_posting_that_replaced_it():
    url = "https://job-boards.greenhouse.io/acme/jobs/{}"
    old, new = (job("Buyer", url.format(i), source="greenhouse") for i in (1001, 1002))
    seen = {}
    run([old], seen)
    scored(seen, old.job_id, "top")
    done = separate_openings.repair(seen, {old.job_id: vars(old)}, [new], lambda *x: False)
    rec = seen[old.job_id]
    assert [w for w, *_ in done] == ["posted again"] and rec["url"] == new.url
    assert "band" not in rec and "digest_unrated" not in rec and rec["first_seen"] == "2026-11-01"
    assert run([new], seen) == []


def test_repair_frees_an_opening_held_by_a_closed_double():
    """One Microsoft role closed in August had taken in 14 later ones."""
    own, later = (job("Data Center PM", MS + i, source="microsoft") for i in ("1970393556749027", "1970393557075669"))
    rec = {"title": own.title, "company": "Acme", "location": own.location, "source": "microsoft", "band": "weak",
           "active": False, "closed": "2026-08-26", "first_seen": "2026-08-13"}
    seen = {"first": {**rec, "url": own.url}, "double": {**rec, "url": later.url}}
    separate_openings.repair(seen, {"first": vars(own), "double": vars(own)}, [], lambda *x: None)
    assert seen["double"]["url"] == own.url and "relinked" not in seen["double"]
    assert run([later], seen) == [later]
