"""Evaluation tracks B and C (src/eval_tracks.py) and run metrics."""
import gzip
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from src import eval_sample, eval_tracks as et, metrics, notify, run_archive
from src.models import Job

NOW = datetime(2026, 12, 22, 4, tzinfo=timezone.utc)
CONFIG = {"target_employers": ["Acme"], "eval_reject_size": 5, "eval_absent_size": 3}


def row(i, title, path, company="Other", outcome="turned_away", desc="", url="", band=None):
    return {"job_id": f"id{i}", "title": title, "company": company, "location": "US",
            "url": url or f"https://x/{i}", "apply_url": "", "source": "indeed", "path": path, "outcome": outcome,
            "description": desc, "band": band, "record": f"id{i}"}


def test_rejects_are_drawn_from_every_gate_and_only_from_rejects():
    rows = [row(1, "Energy Program Manager", "keyword_reject", "Acme"),
            row(2, "Director, Power", "screen_drop"),
            row(3, "Grid Lead", "remembered_drop", "Acme"),
            row(4, "Member of Staff", "passed_over", desc="substation and switchgear work"),
            row(5, "Accountant", "excluded"),
            row(6, "Director, Stored", "passed_screen", "Acme", "new"),
            row(7, "Substation Lead", "tracked", "Acme", "tracked")]
    got = et.draw_rejects(rows, CONFIG, 5, NOW)
    assert {(r["_id"], r["_shown"]) for r in got} == {
        ("id1", "B:keyword/priority"), ("id2", "B:screen/any"), ("id3", "B:remembered/priority"),
        ("id4", "B:keyword/unconventional"), ("id5", "B:keyword/any")}
    assert got == et.draw_rejects(list(reversed(rows)), CONFIG, 5, NOW)      # the same all week
    more = rows + [row(i, "Accountant", "excluded") for i in range(20, 28)]
    assert len(et.draw_rejects(more, CONFIG, 20, NOW)) == 5                  # one per title
    assert "id3" not in {r["_id"] for r in et.draw_rejects(
        rows, CONFIG, 5, NOW, {"s": {"company": "Acme", "title": "Grid Lead"}})}
    assert len(et.draw_rejects(rows, CONFIG, 20, NOW)) == 5 and not et.draw_rejects(rows, CONFIG, 0, NOW)


WD = "https://t.wd12.myworkdayjobs.com/en-US/S/job/"


@pytest.mark.parametrize("site, production, code", [
    # Career-site sitemap URL, the link production stores, the shared id.
    # Trane's JR-3747 has four digits; both URLs are the employer's own.
    ("https://careers.tranetechnologies.com/global/en/job/JR-3747/Product-Management-Leader-CDU",
     "https://tranetechnologies.wd12.myworkdayjobs.com/en-US/Trane_Technologies_Careers/job/"
     "Dallas-Texas/Product-Management-Leader---CDU_JR-3747", "JR3747"),
    ("https://careers.tranetechnologies.com/global/en/job/JR-3747/Product-Management-Leader-CDU",
     "https://tranetechnologies.wd12.myworkdayjobs.com/Trane_Technologies_Careers/job/"
     "Dallas-Texas/Product-Management-Leader---CDU_JR-3747/apply", "JR3747"),
    ("https://careers.tranetechnologies.com/global/en/job/JR-9929/Data-Center-HVAC-Field-Service-Engineer",
     WD + "Davidson-North-Carolina/Data-Center-Field-Service-Engineer_JR-9929-1", "JR9929"),
    ("https://careers.tranetechnologies.com/global/en/job/JR-94/Sr-Controls-Technician",
     WD + "Atlanta/Sr-Controls-Technician_JR-94-1", "JR94"),
    ("https://careers.tranetechnologies.com/global/en/job/92507011/Digital-Portfolio-Director",
     WD + "Shanghai-Shanghai/Digital-Portfolio-Director_92507011-1", "92507011"),
    ("https://careers.qtsdatacenters.com/us/en/job/R2026-0983/Critical-Environment-Engineer",
     WD + "US-KS/Critical-Environment-Engineer_R2026-0983-1", "R20260983"),
    ("https://careers.gevernova.com/excitation-instructor/job/26-2722",
     WD + "Houston/Excitation-Instructor_26-2722-2", "262722"),
    ("https://careers.gevernova.com/tooling-technician/job/R5061838",
     WD + "Niskayuna/Tooling-Technician_R5061838-1", "R5061838"),
    ("https://careers.equinix.com/product-manager/job/JR-164857",
     WD + "Toronto/Product-Manager_JR-164857", "JR164857"),
    ("https://jobs.nvidia.com/careers/job/893398782239-senior-dsx-engineer-us-ca?domain=nvidia.com",
     "https://jobs.nvidia.com/careers/job/893398782239?utm_source=1234567&domain=nvidia.com",
     "893398782239"),
    ("https://jobs.apple.com/en-us/details/200700395-6172/energy-lead",
     "https://jsv3.recruitics.com/redirect?rx_cid=3427000&rx_jobId=200700395-6172-en-US&rx_url=x",
     "200700395"),
    ("https://jobs.nexteraenergy.com/job/Juno-Beach-Trader-FL-33408/1460305500/",
     "https://jobs.nexteraenergy.com/job/Juno-Beach-Trader-II-FL-33408/1460305500", "1460305500"),
    ("https://jobs.xcelenergy.com/category-manager/job/0C7E15B88C1ABFDDA5AA14E51E3C468B",
     "https://jobs.xcelenergy.com/category-manager/job/0c7e15b88c1abfdda5aa14e51e3c468b",
     "0C7E15B88C1ABFDDA5AA14E51E3C468B"),
])
def test_a_sitemap_url_and_the_stored_link_share_one_id(site, production, code):
    assert et._ids(site) == et._ids(production) == {code}


@pytest.mark.parametrize("url", [
    "https://jobs.x.com/job/Juno-Beach-Lead-FL-33408/",                    # zip code
    "https://jobs.x.com/job/33408/",
    "https://jobs.x.com/job/Hyderabad-Lead-500081/",                       # six-digit postcode
    "https://jobs.x.com/job/Lead-500-MW-JR-3747-campus/",                  # inside a title
    "https://www.indeed.com/viewjob?jk=2eb3747cd8760632",                  # aggregator
    "https://www.linkedin.com/jobs/view/4012345678",
    "https://jobs.x.com/careers?utm_campaign=20261221&location=95204",     # not an id parameter
    WD + "Fort-Worth-TX-15060-Blue-Mound-Rd/Project-Manager",
    WD + "Amarillo-TX-79109/Lead_79109", "", None])
def test_other_numbers_in_a_url_are_not_ids(url):
    assert et._ids(url) == set()


def test_a_copy_number_is_not_a_year():
    assert et._ids(WD + "Dallas/Lead_JR-2026-1") == et._ids("https://x.com/job/JR-2026/Lead") == {"JR2026"}
    assert et._ids(WD + "Dallas/Lead_JR-20261") == {"JR20261"}


def test_different_short_requisitions_do_not_match():
    a, b, c = (et._ids(WD + f"Dallas/Lead_{r}") for r in ("JR-3747", "JR-37471", "R-3747"))
    assert not a & b and not a & c
    assert et._ids(WD + "Dallas/Lead_R2026-15") != et._ids(WD + "Dallas/Lead_R2026-16")


PAGE = ('<title>{t} | Acme</title>"datePosted":"2026-12-15T11:00:00"'
        ' "addressCountry": {{"@type": "Country", "name": "{c}"}}')
SITE = {
    "https://a/sitemap.xml": "<sitemapindex><loc>https://a/map-en.xml</loc><loc>https://a/map-de.xml</loc>"
                             "<loc>https://a/sitemap-content.xml</loc></sitemapindex>",
    "https://a/map-en.xml": "<urlset>" + "".join(f"<loc>https://a/{s}/job/{i}</loc>" for s, i in [
        ("energy-lead", 1000001), ("power-director", 1000002), ("grid-manager", 1000003),
        ("plant-director", 1000004), ("product-lead", 1000005), ("chief-of-staff", 1000006)])
        + "<loc>https://a/about</loc></urlset>",
    "https://a/energy-lead/job/1000001": PAGE.format(t="Energy Lead", c="United States"),
    "https://a/power-director/job/1000002": PAGE.format(t="Power Director in Dayton, Ohio, United States of America", c="US"),
    "https://a/grid-manager/job/1000003": PAGE.format(t="Grid Manager", c="US"),
    "https://a/plant-director/job/1000004": PAGE.format(t="Plant Director", c="DE"),
    "https://a/product-lead/job/1000005": PAGE.format(t="Product Lead", c="US"),
    "https://a/chief-of-staff/job/1000006": "<title></title>",
}


def test_an_employers_own_list_is_checked_against_the_run():
    rows = [row(1, "Energy Lead", "tracked", "Acme", "tracked", url=WD + "x_1000001-1"),
            row(2, "Power Director", "keyword_reject", "Acme", url=WD + "x_1000002"),
            row(3, "Grid Manager", "tracked", "Acme", "tracked", url="https://w/none")]
    c = et.check({"company": "Acme", "sitemap": "https://a/sitemap.xml"}, rows, {}, NOW,
                 SITE.__getitem__, pause=0)
    assert (c["listed"], c["foreign"], c["unreadable"]) == (6, 1, 1)
    assert c["leads"] == {"stored": 1, "keyword_reject": 1, "unclear": 1, "absent": 1}
    assert [a["title"] for a in c["absent"]] == ["Product Lead"]
    line = et.coverage_line(c)
    assert "4 looked up: 1 stored, 1 filtered out, 1 not fetched, 1 unclear" in line
    (shown,) = et.draw_absent([c], 3, NOW)
    assert shown["_shown"] == "C:absent"
    # Dropped on an earlier run: not a discovery miss.
    old = {"k": "2026-12-01 | v:abc | Product Lead @ Acme"}
    c = et.check({"company": "Acme", "sitemap": "https://a/sitemap.xml"}, rows, {}, NOW,
                 SITE.__getitem__, pause=0, screened=old)
    assert not c["absent"] and c["leads"]["unclear"] == 2
    # Its source failed: counted, never shown as a miss.
    (c,) = et.discovery({"coverage_sitemaps": [{"company": "Acme", "sitemap": "https://a/sitemap.xml"}]},
                        rows, {}, NOW, SITE.__getitem__, health=[{"source": "paradox:Acme", "status": "partial"}])
    assert c["absent"] and not et.draw_absent([c], 3, NOW) and "may only mean late" in et.coverage_line(c)


def test_an_empty_or_unreadable_site_is_an_error_not_a_zero():
    for site in ({"s": "<html>are you a robot</html>"},
                 {"s": "<loc>https://a/energy-lead/job/1000001</loc>",
                  "https://a/energy-lead/job/1000001": "<title>Careers at Acme</title>"}):
        (c,) = et.discovery({"coverage_sitemaps": [{"company": "Acme", "sitemap": "s"}]},
                            [], {}, NOW, site.__getitem__)
        assert c["error"]


def test_too_new_and_possibly_old_drops_are_not_misses():
    def go(posted, screened):
        page = f'<title>Energy Lead | Acme</title>"datePosted":"{posted}" "addressCountry":"US"'
        site = {"s": "<loc>https://a/energy-lead/job/1000001</loc>",
                "https://a/energy-lead/job/1000001": page}
        return et.check({"company": "Acme", "sitemap": "s"}, [], {}, NOW, site.__getitem__,
                        pause=0, screened=screened)["leads"]
    assert go("2026-12-21T09:00:00", {}) == {"too new": 1}
    assert go("2026-11-10", {"k": "2026-11-21"}) == {"absent_old": 1}
    assert go("", {}) == {"absent_old": 1}      # undated: shown, cause unknown
    assert go("2026-11-25", {"k": "2026-11-21"}) == {"absent": 1}
    assert go("Wed Nov 25 08:00:00 UTC 2026", {"k": "2026-11-21"}) == {"absent": 1}


def test_an_employers_source_is_troubled_when_empty_or_behind_a_late_cache():
    health = [{"source": "microsoft", "status": "empty"}, {"source": "workday-cache", "status": "failed"},
              {"source": "workday:trane", "status": "ok"}]
    assert et._trouble("Microsoft", health) == "empty"
    assert et._trouble("Trane", health, workday=True) == "failed" and not et._trouble("Trane", health)


def test_one_graded_slot_goes_to_a_title_without_a_lead_word():
    a = lambda i, lead: {"title": f"T{i}", "company": "Acme", "url": f"u{i}", "lead": lead, "state": "absent"}
    got = et.draw_absent([{"absent": [a(i, i < 5) for i in range(8)]}], 3, NOW)
    assert sorted(int(r["title"][1:]) < 5 for r in got) == [False, True, True]
    assert et.is_lead("Manager, Interconnection") and et.is_lead("Land Acquisition Manager")


def test_page_facts():
    f = et.page_facts('<title>Program Manager – Energy Storage | Acme</title>'
                      '"addressCountry":"CA" "addressCountry":"US"')
    assert (f["title"], f["country"]) == ("Program Manager – Energy Storage", "US")


def test_a_failed_employer_is_unknown_not_covered_and_employers_rotate():
    cfg = {"coverage_sitemaps": [{"company": f"E{i}", "sitemap": f"https://e{i}"} for i in range(9)]}
    def down(url): raise ValueError("refused")
    weeks = [{c["employer"] for c in et.discovery(cfg, [], {}, NOW + timedelta(weeks=w), down)}
             for w in range(3)]
    assert set.union(*weeks) == {f"E{i}" for i in range(9)}      # across the year's end too
    (c, *_) = et.discovery(cfg, [], {}, NOW, down)
    assert "could not be checked" in et.coverage_line(c) and not et.draw_absent([c], 3, NOW)
    assert et.weekly(cfg, {}, [], NOW)["checks"] == []      # no archive: nothing to compare


def test_grades_are_tallied_apart_and_what_was_shown_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(et, "LOG", tmp_path / "log.json")
    rec = {"title": "Lead", "company": "Acme", "_id": "id1", "_shown": "B:keyword/priority"}
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(eval_sample.grade_url("o/r", rec, "yes", NOW)).query)
    issue = {"created_at": "1", "author_association": "OWNER", "title": q["title"][0], "body": q["body"][0]}
    counts = eval_sample.tally([issue])
    assert counts == {"B:keyword/priority": {"yes": 1, "no": 0}}
    assert "B:keyword/priority" in eval_sample.report(counts)
    later = {**issue, "created_at": "2", "body": issue["body"].replace("B:keyword/priority", "strong")}
    assert eval_sample.tally([issue, later]) == {**counts, "strong": {"yes": 1, "no": 0}}
    tracks = {"rejects": [rec], "absent": [], "checks": [{"employer": "Acme", "error": "x"}]}
    et.record(NOW, [{"title": "A", "band": "top", "_id": "id2"}], tracks)
    et.record(NOW, [{"title": "A", "band": "top", "_id": "id2"}], tracks)       # replaces the week
    (entry,) = json.loads(et.LOG.read_text())
    assert [s["shown"] for s in entry["shown"]] == ["top", "B:keyword/priority"]
    assert entry["coverage"][0]["error"] == "x"


def test_the_digest_shows_both_tracks():
    tracks = {"rejects": [{"title": "Lead", "company": "Acme", "location": "", "url": "https://x/1",
                           "_id": "i", "_shown": "B:screen/any", "_path": "screen_drop"}],
              "checks": [{"employer": "Acme", "error": "refused"}],
              "absent": [{"title": "Grid", "company": "Acme", "location": "", "url": "https://x/2",
                          "_id": "k", "_shown": "C:absent"}]}
    body = notify.build_digest([], [], tracks=tracks)
    assert "rightly filtered out" in body and "screen drop" in body
    assert "could not be checked" in body and "not on record" in body


def test_metrics_row(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, "FILE", tmp_path / "m.json")
    a = Job(title="Lead", company="Acme", location="US", url="u", source="indeed", key="id1")
    b = Job(title="Lead", company="Acme", location="CA", url="v", source="workday", key="id9")
    kw = dict(started=NOW - timedelta(minutes=61), now=NOW, raw=[a, b], merged={"id9": "id1"},
              archive=[row(1, "Lead", "restored", outcome="new", band="top"),
                       row(2, "Dud", "dropped_again"), row(3, "Old", "tracked", outcome="tracked"),
                       row(4, "Copy", "rescued", outcome="tracked", band="top"),
                       {**row(5, "Lead", "screen_drop", "Acme"), "source": "phenom"}],
              new_ids={"id1"}, before={"id1": None, "id5": "top"}, seen={"id1": {"band": "top", "title": "Lead", "company": "Acme",
                                             "date_posted": "2026-12-20", "first_seen": "2026-12-22",
                                             "first_seen_at": "2026-12-22T04:00:00Z"}},
              screen_stats={"screened": 5}, scored=41, digest=True,
              health=[{"source": "x", "status": "failed"}, {"source": "y", "status": "ok"}])
    metrics.add(**kw)
    metrics.add(**kw)
    r, _ = json.loads(metrics.FILE.read_text())
    assert (r["minutes"], r["scoring_calls"], r["failed_sources"]) == (61.0, 2, ["x"])
    assert r["ratings_by_path"] == {"dropped_again": {"turned_away": 1}, "restored": {"top": 1},
                                    "rescued": {"tracked": 1}}
    assert len(r["second_look"]) == 1
    assert r["fits"][0]["channels"] == ["indeed", "phenom", "workday"] and r["second_look"][0]["band"] == "top"
    assert r["channels_of_recent_fits"] == {"id1": ["indeed", "phenom", "workday"]}
    metrics.add(**{**kw, "archive": None})          # never fails the run


# ---- findings of the 2026-12-21 review --------------------------------------

def _site(pages):
    """{sitemap and pages} of (slug, id, html)."""
    return {"s": "".join(f"<loc>https://a/{s}/job/{i}</loc>" for s, i, _ in pages),
            **{f"https://a/{s}/job/{i}": h for s, i, h in pages}}


def test_a_sites_restamped_date_is_not_used():
    page = lambda t, day: f'<title>{t} | Acme</title>"datePosted":"{day}" "addressCountry":"US"'
    words = ["energy", "power", "grid", "solar", "battery", "storage", "fuel", "cooling"]

    def go(days):
        site = _site([(f"{w}-lead", 1000001 + i, page(f"{w} lead", d)) for i, (w, d) in enumerate(zip(words, days))])
        return et.check({"company": "Acme", "sitemap": "s"}, [], {}, NOW, site.__getitem__, pause=0)
    c = go(["2026-12-10"] * 5 + ["2026-12-01", "2026-12-02", "2026-12-03"])
    assert c["restamped"] == "2026-12-10" and c["leads"] == {"absent_old": 5, "absent": 3}
    assert sorted({a["posted"] for a in c["absent"]}) == ["", "2026-12-01", "2026-12-02", "2026-12-03"]
    c = go([f"2026-12-0{i + 1}" for i in range(8)])
    assert not c["restamped"] and c["leads"] == {"absent": 8}
    # Three real postings yesterday are neither a restamp nor a miss.
    assert go(["2026-12-21"] * 3 + ["2026-12-01", "2026-12-02"])["leads"] == {"too new": 3, "absent": 2}
    assert go(["2026-12-21"] * 8)["leads"] == {"too new": 8}


def test_a_requisition_drafted_earlier_and_posted_today_is_too_new():
    site = _site([("energy-lead", 1000001, '<title>Energy Lead | Acme</title>"datePosted":"2026-12-21" '
                   '"dateCreated":"2026-12-01T00:00:00" "addressCountry":"US"')])
    c = et.check({"company": "Acme", "sitemap": "s"}, [], {}, NOW, site.__getitem__, pause=0)
    assert c["leads"] == {"too new": 1}


def test_the_source_warning_is_never_cut_from_the_digest():
    group = {"stored": 10, "keyword_reject": 10, "absent": 10, "absent_old": 10, "unclear": 10, "too new": 10}
    c = {"employer": "Trane Technologies", "listed": 1078, "leads": group, "others": group, "unreadable": 12,
         "cut_short": True, "troubled": "partial"}
    body = notify.build_digest([], [], tracks={"rejects": [], "checks": [c], "absent": []})
    assert "may only mean late" in body


def test_the_earliest_date_a_page_gives_is_taken():
    # Trane's JR-3747 page, 2026-12-21.
    assert et.page_facts('"datePosted":"2026-10-23" "postedDate":"2026-05-04T00:00:00.000+0000" '
                         '"dateCreated":"2026-05-04T23:03:26.056+0000"')["posted"] == "2026-05-04"
    # Apple's, inside a quoted script.
    assert et.page_facts('\\"postDateInGMT\\":\\"2026-10-27T20:35:14.296+00:00\\"')["posted"] == "2026-10-27"


@pytest.mark.parametrize("title", [
    "Lead Engineer (L5) | Technical Leadership for Critical Operations",
    "Expert Consultant, Electric Compliance Strategic Data Platform Verification - Location Flexible, Oakland",
])
def test_a_remembered_drop_is_recognized_by_its_title(title):
    mark = f"2026-12-05 | v:1a2b3c4d | {title[:90]} @ Acme"
    site = _site([("lead-engineer-expert-consultant-electric-compliance-strategic-data-platform-verification",
                   1000001, f'<title>{title} | Acme</title>"datePosted":"2026-12-01" "addressCountry":"US"')])
    for m in (mark, mark.replace("v:1a2b3c4d | ", "")):
        c = et.check({"company": "Acme", "sitemap": "s"}, [], {}, NOW, site.__getitem__, pause=0,
                     screened={"k": m})
        assert (c["leads"] or c["others"]) == {"unclear": 1}


def test_every_reject_pool_gets_its_turn():
    rows = [r for i in range(9) for r in (
        row(f"a{i}", f"Energy Manager {i}", "keyword_reject", "Acme"),
        row(f"b{i}", f"Screened {i}", "screen_drop"),
        row(f"c{i}", f"Remembered {i}", "remembered_drop", "Acme"),
        row(f"d{i}", f"Member of Staff {i}", "passed_over", desc="substation and switchgear work"),
        row(f"e{i}", f"Accountant {i}", "excluded"))]
    shown = [r["_shown"] for w in range(5) for r in et.draw_rejects(rows, CONFIG, 4, NOW + timedelta(weeks=w))]
    assert {p: shown.count(p) for p in shown} == dict.fromkeys(
        ("B:keyword/priority", "B:screen/any", "B:remembered/priority", "B:keyword/unconventional",
         "B:keyword/any"), 4)


def test_an_employer_known_only_through_indeed_is_judged_by_that_watch():
    health = [{"source": "indeed-watch (3/9 producing)", "status": "partial"},
              {"source": "indeed-watch:Apple", "status": "failed"}, {"source": "indeed-watch:Trane", "status": "failed"},
              {"source": "workday:trane", "status": "ok"}]
    assert et._trouble("Apple", health) == "failed" and not et._trouble("Trane", health)


# ---- nothing here may cost the digest ---------------------------------------

def test_a_site_that_never_finishes_is_cut_off(monkeypatch):
    monkeypatch.setattr(et, "HARD_LIMIT_S", 0.05)
    began = time.monotonic()
    (c,) = et.discovery({"coverage_sitemaps": [{"company": "Acme", "sitemap": "s"}]}, [], {}, NOW,
                        lambda url: time.sleep(5))
    assert "not finished" in c["error"] and time.monotonic() - began < 2


class _Posted:
    status_code = 201
    json = staticmethod(lambda: {"html_url": "u"})


@pytest.mark.parametrize("bad", [
    {"title": "Lead"},                                      # no _path: rendering raises
    {"title": "Lead", "company": "x" * 70000, "location": "", "url": "https://x/1", "_id": "i",
     "_shown": "B:screen/any", "_path": "screen_drop"}])    # over GitHub's limit
def test_the_digest_goes_out_without_a_broken_evaluation_section(bad, monkeypatch):
    sent = []
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(notify.requests, "post", lambda url, **kw: sent.append(kw["json"]) or _Posted)
    tracks = {"rejects": [bad], "checks": [{"employer": "Acme", "error": "x"}], "absent": []}
    assert notify.post_issue([], [], tracks=tracks)
    assert "filtered out?" not in sent[0]["body"] and len(sent[0]["body"]) < 60000
    assert tracks["rejects"] == [] and tracks["checks"]     # not logged as shown


def test_a_cut_off_archive_reads_as_none(tmp_path):
    whole = gzip.compress(b'{"a": 1}\n' * 500)
    (tmp_path / "a.gz").write_bytes(whole[:len(whole) // 2])
    assert run_archive.rows_or_empty(tmp_path / "a.gz") == []
    assert run_archive.rows_or_empty(tmp_path / "none.gz") == []
