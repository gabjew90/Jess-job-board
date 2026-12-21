"""The independent evaluation sample (src/eval_sample.py)."""
from datetime import datetime, timezone
from urllib.parse import unquote

from src import eval_sample as es, notify

NOW = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)   # a Monday


def rec(n, band, **extra):
    return {f"k{band}{n}": {"title": f"Role {band} {n}", "company": "Acme", "band": band,
                            "first_seen": "2026-12-18", "url": f"https://x/{band}/{n}", **extra}}


def seen(**per_band):
    out = {}
    for band, n in per_band.items():
        for i in range(n):
            out.update(rec(i, band))
    return out


def test_draw_spreads_over_the_bands_weakest_first_and_is_stable_all_week():
    s = seen(top=5, strong=5, possible=5, weak=5, misfit=5)
    got = es.draw(s, 7, NOW)
    assert [r["band"] for r in got] == ["weak", "possible", "strong", "misfit", "top",
                                        "weak", "possible"]
    assert es.draw(s, 7, NOW.replace(day=22)) == got            # same ISO week
    assert es.draw(s, 0, NOW) == []


def test_draw_leaves_out_old_postings_and_ones_the_owner_acted_on():
    s = {**rec(1, "top", first_seen="2026-12-01"), **rec(2, "top", applied="2026-12-19"),
         **rec(3, "top", verdicts_applied=[5]), **rec(4, "top", hidden=True),
         **rec(5, "top")}
    assert [r["_id"] for r in es.draw(s, 5, NOW)] == ["ktop5"]


def test_grades_never_reach_the_scorer():
    url = es.grade_url("o/r", {"_id": "abc", "title": "T", "company": "C", "band": "weak"}, "yes", NOW)
    title = unquote(url.split("&title=")[1].split("&")[0])
    assert title.startswith("eval:") and not title.lower().startswith("feedback")
    assert "labels=eval-sample" in url and "labels=feedback" not in url


def test_tally_counts_the_last_grade_per_posting():
    body = lambda g, j, b: es.BODY.format(grade=g, job_id=j, band=b, week="2026-W52")
    own = {"author_association": "OWNER"}
    issues = [{"created_at": "1", "body": body("no", "a", "weak"), **own},
              {"created_at": "2", "body": body("yes", "a", "weak"), **own},
              {"created_at": "3", "body": body("yes", "b", "top"), **own},
              {"created_at": "4", "body": body("no", "c", "top"),
               "author_association": "NONE", "user": {"login": "jess"}},
              {"created_at": "5", "body": body("yes", "d", "top"),
               "author_association": "NONE", "user": {"login": "stranger"}},
              {"created_at": "6", "body": "unrelated", **own}]
    assert es.tally(issues, ["jess"]) == {"weak": {"yes": 1, "no": 0}, "top": {"yes": 1, "no": 1}}
    assert "top                    1/2 wanted (50%)" in es.report(es.tally(issues, ["jess"]))


def test_digest_section():
    sample = es.draw(seen(weak=1, top=1), 2, NOW)
    body = notify.build_digest([], sample=sample)
    assert "Weekly sample: would you want to see these?" in body
    assert body.count("✓ yes") == 2 and "rated weak" in body
    assert "Weekly sample" not in notify.build_digest([], sample=[])
