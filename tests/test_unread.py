"""Searches that answered but left results unread (issue 400)."""
import json

import pytest

from src import dashboard, health, notify
from src.sources import career_sites, hyperscalers, successfactors, workday


class Resp:
    status_code = 200

    def __init__(self, body=None, text=""):
        self.body, self.text = body, text

    def json(self):
        return self.body

    def raise_for_status(self):
        pass


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(health, "FILE", tmp_path / "health.json")
    monkeypatch.setattr(workday, "_cache", {})
    for m in (career_sites, hyperscalers, successfactors, workday):
        monkeypatch.setattr(m.time, "sleep", lambda s: None)


def summary():
    health.save_run()
    return {s["source"]: s for s in health.summary()}


def answers(monkeypatch, module, resp, method="get"):
    calls = []
    monkeypatch.setattr(module.requests, method, lambda url, **kw: calls.append(url) or resp)
    return calls


def coverage(source):
    return tuple(health._current[source][k] for k in health.COVERAGE)


def test_an_answered_search_with_more_results_is_not_ok():
    for total in (983, 12):
        health.searched("amazon", "a", min(20, total), total)
        health.record("amazon", ok=True, count=min(20, total))
    health.searched("google", "a", 4, 4)
    health.record("google", ok=True, count=4)
    s = summary()
    assert s["amazon"]["status"] == "truncated"
    assert s["amazon"]["unread"] == "1 of 2 searches left results unread (read 20 of 983)"
    assert s["google"]["status"] == "ok" and s["google"]["unread"] == ""
    saved = json.loads(health.FILE.read_text())["runs"][-1]["sources"]
    assert saved["google"] == {"ok": True, "count": 4, "error": None}
    assert saved["amazon"]["total"] == 983 and "tried" not in saved["amazon"]


def test_failed_searches_and_unread_results_are_told_apart():
    health.searched("microsoft", "a", 10, 776)
    health.record("microsoft", ok=True, count=10)
    health.record("microsoft", ok=False, error="429")
    m = summary()["microsoft"]
    assert m["status"] == "partial" and m["error"] == "1 of 2 searches failed: 429"
    assert m["unread"] == "1 of 1 searches left results unread (read 10 of 776)"


def test_without_a_total_a_full_answer_counts_as_cut():
    health.searched("jobspy:indeed", "a", 50, None, limit=50)
    health.searched("jobspy:indeed", "b", 49, None, limit=50)
    health.record("jobspy:indeed", ok=True, count=99)
    health.searched("indeed-watch:A", "q", 50, None, limit=50)
    health.record("indeed-watch:A", ok=True, count=50)
    for company, n in (("B", 3), ("C", 0)):
        health.searched(f"indeed-watch:{company}", "q", n, None, limit=50)
        health.record(f"indeed-watch:{company}", ok=True, count=n)
    s = summary()
    assert s["jobspy:indeed"]["unread"] == "1 of 2 searches left results unread (1 returned the most one search can)"
    assert s["indeed-watch (2/3 producing)"]["status"] == "truncated"
    assert s["indeed-watch (2/3 producing)"]["unread"].startswith("1 of 3 searches")


def test_searches_with_and_without_a_total_are_counted_apart():
    health.searched("workday:acme", "a", 20, 0, limit=20)
    health.searched("workday:acme", "b", 20, 30, limit=20)
    health.record("workday:acme", ok=True, count=40)
    assert summary()["workday:acme"]["unread"] == (
        "2 of 2 searches left results unread (read 20 of 30; 1 returned the most one search can)")


def test_a_total_below_the_results_returned_is_not_believed():
    health.searched("workday:acme", "a", 20, 0, limit=20)
    assert coverage("workday:acme") == (1, 1, 0, 0, 1)


def test_the_board_shows_it_and_the_digest_does_not():
    health.searched("amazon", "a", 20, 983)
    health.record("amazon", ok=True, count=20)
    rows = list(summary().values())
    assert "read 20 of 983" in dashboard._health_row(rows[0]) and "truncated" in dashboard._health_row(rows[0])
    assert "amazon" not in notify.build_digest([], health_summary=rows)
    assert notify.outages(rows) == []


def test_microsoft_amazon_and_google_read_the_sites_total(monkeypatch, tmp_path):
    monkeypatch.setattr(hyperscalers, "PILOT_FILE", tmp_path / "pilot.json")
    monkeypatch.setattr(hyperscalers, "PILOT_RUNS", 0)
    answers(monkeypatch, hyperscalers, Resp({"data": {"count": 776, "positions": []}}))
    hyperscalers.fetch_microsoft(["a"], {"title_exclusions": []})
    answers(monkeypatch, hyperscalers, Resp({"hits": 983, "jobs": [{}] * 20}))
    hyperscalers.fetch_amazon("a")
    entry = ["1", "PM", "", [None, ""], [None, ""], None, None, "Google", None, [["Austin"]]]
    blob = "AF_initDataCallback({key: 'ds:1', data:" + json.dumps([[entry], None, 403, 20]) + ", sideChannel: {}});"
    answers(monkeypatch, hyperscalers, Resp(text=blob))
    assert len(hyperscalers.fetch_google("a")) == 1
    assert coverage("microsoft") == (1, 1, 0, 776, 0)
    assert coverage("amazon") == (1, 1, 20, 983, 0) and coverage("google") == (1, 1, 1, 403, 0)


@pytest.mark.parametrize("provider,resp,expected,requests", [
    ("jibe", Resp({"totalCount": 356, "jobs": [{}]}), (1, 1, 1, 356, 0), 1),
    ("smartrecruiters", Resp({"totalFound": 181, "content": []}), (1, 1, 0, 181, 0), 1),
    ("eightfold", Resp({"data": {"count": 453, "positions": [{"id": i} for i in range(10)]}}), (1, 1, 20, 453, 0), 12),
    ("paradox", Resp(text="window.__PRELOAD_STATE__ = " + json.dumps(
        {"jobSearch": {"totalJob": 90, "jobs": [{}] * 10}})), (1, 1, 20, 90, 0), 2),
    ("phenom", Resp(text='"eagerLoadRefineSearch": ' + json.dumps(
        {"status": 200, "totalHits": 236, "data": {"jobs": [{}] * 10}})), (1, 1, 20, 236, 0), 2),
    ("phenom", Resp(text='"eagerLoadRefineSearch": ' + json.dumps(
        {"status": 200, "totalHits": 3, "data": {"jobs": [{}] * 3}})), (1, 0, 0, 0, 0), 1),
])
def test_career_sites_report_it_and_send_no_extra_request(monkeypatch, provider, resp, expected, requests):
    calls = answers(monkeypatch, career_sites, resp)
    entry = {"provider": provider, "company": "X", "base": "https://x", "domain": "x.com", "company_id": "X"}
    career_sites.fetch({"career_sites": [entry], "search_terms": ["a"]})
    assert coverage(f"{provider}:X") == expected and len(calls) == requests
    assert health._current[f"{provider}:X"]["ok"]


@pytest.mark.parametrize("label,expected", [
    ('<span class="paginationLabel" aria-label="Results 1 – 25">Results <b>1 – 25</b> of <b>1,103</b></span>', (1, 1, 1, 1103, 0)),
    ('<span class="paginationLabel" aria-label="Results 1 – 1">Results <b>1 – 1</b> of <b>1</b></span>', (1, 0, 0, 0, 0)),
    ("", (1, 0, 0, 0, 0)),
    ('<span class="paginationLabel">1 – 1 of 1</span><b>Posted</b> in <b>2026</b>', (1, 0, 0, 0, 0)),
])
def test_successfactors_reads_the_pagination_label(monkeypatch, label, expected):
    monkeypatch.setattr(successfactors, "_description", lambda url: "")
    row = ('<tr class="data-row"><td><a class="jobTitle-link" href="/job/a/1/">PM</a>'
           '<span class="jobLocation">Oakland</span></td></tr>')
    answers(monkeypatch, successfactors, Resp(text=label + row))
    successfactors.fetch_board({"base": "https://x", "company": "PG&E"}, ["a"])
    assert coverage("successfactors:PG&E") == expected


BOARD = {"tenant": "acme", "host": "acme.wd1.myworkdayjobs.com", "site": "Careers", "company": "Acme"}


def test_workday_totals_survive_the_cache(monkeypatch):
    posts = [{"title": f"R{i}", "externalPath": f"/job/{i}"} for i in range(20)]
    answers(monkeypatch, workday, Resp({"total": 140, "jobPostings": posts}), "post")
    config = {"workday_boards": [BOARD], "search_terms": ["a", "b"], "workday_cache_url": "https://x"}
    monkeypatch.setattr(workday, "TENANT_GAP", 0)
    jobs = workday.fetch_direct(config)
    built = json.loads(json.dumps(health._current))
    assert coverage("workday:acme") == (2, 2, 40, 280, 0)
    health._current.clear()
    from datetime import datetime, timezone
    answers(monkeypatch, workday, Resp({"fetched_at": datetime.now(timezone.utc).isoformat(), "boards": built,
                                        "jobs": [j.to_dict() for j in jobs], "alive": {}}))
    workday.fetch(config)
    assert coverage("workday:acme") == (2, 2, 40, 280, 0)
    assert summary()["workday:acme"]["status"] == "truncated"


def test_facet_boards_count_the_postings_they_got(monkeypatch):
    posts = [{"title": f"R{i}", "externalPath": f"/job/{i}"} for i in range(20)]
    board = {**BOARD, "facet_sets": [{"facets": {"f": ["1"]}}]}

    def run(*pages, total=35):
        health._current.clear()
        left = list(pages)
        monkeypatch.setattr(workday.requests, "post",
                            lambda url, **kw: Resp({"total": total, "jobPostings": left.pop(0)}))
        workday.fetch_facets(board)
        return coverage("workday:acme")
    assert run(posts, posts[:15]) == (1, 0, 0, 0, 0)
    assert run(posts, []) == (1, 1, 20, 35, 0)          # the second page came back empty
    assert run(posts, total=0) == (1, 1, 0, 0, 1)
    monkeypatch.setattr(workday, "FACET_CAP", 20)
    assert run(posts) == (1, 1, 20, 35, 0)
