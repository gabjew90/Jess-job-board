"""Evaluation tracks B and C (src/eval_tracks.py) and run metrics."""
import json
from datetime import datetime, timedelta, timezone

from src import eval_sample, eval_tracks as et, metrics, notify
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


def test_ids_skip_zip_codes_and_read_the_year_form():
    assert et._ids("https://jobs.x.com/job/Juno-Beach-Lead-FL-33408/1447633500/") == {"1447633500"}
    assert et._ids("https://careers.qts.com/us/en/job/R2026-2427/VP") == {"20262427"}
    assert et._ids("https://ge.wd5.myworkdayjobs.com/S/job/US/Lead_R5060187") == et._ids(
        "https://careers.gevernova.com/lead/job/R5060187") == {"5060187"}
    assert et._ids("https://t.wd12.myworkdayjobs.com/T/job/US/Lead_JR-12528-1") == et._ids(
        "https://careers.trane.com/en/job/JR-12528/Lead") == {"12528"}
    assert et._ids("https://careers.gevernova.com/lead/job/26-2846") == {"262846"}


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
    rows = [row(1, "Energy Lead", "tracked", "Acme", "tracked", url="https://w/x_R1000001"),
            row(2, "Power Director", "keyword_reject", "Acme", url="https://w/x_1000002"),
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
    assert go("2026-11-10", {"k": "2026-11-21"}) == {"unclear": 1}
    assert go("2026-11-25", {"k": "2026-11-21"}) == {"absent": 1}
    assert go("Wed Nov 25 08:00:00 UTC 2026", {"k": "2026-11-21"}) == {"absent": 1}


def test_an_employers_source_is_troubled_when_empty_or_behind_a_late_cache():
    health = [{"source": "microsoft", "status": "empty"}, {"source": "workday-cache", "status": "failed"},
              {"source": "workday:trane", "status": "ok"}]
    assert et._trouble("Microsoft", health) == "empty"
    assert et._trouble("Trane", health, workday=True) == "failed" and not et._trouble("Trane", health)


def test_one_graded_slot_goes_to_a_title_without_a_lead_word():
    a = lambda i, lead: {"title": f"T{i}", "company": "Acme", "url": f"u{i}", "lead": lead}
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
