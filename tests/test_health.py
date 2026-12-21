"""Source health: partial failures, and what a quiet day still reports."""
import json
import sys

import pytest

from src import health, notify


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(health, "FILE", tmp_path / "health.json")


def summary():
    health.save_run()
    return {s["source"]: s for s in health.summary()}


def test_a_source_with_some_failed_searches_is_partial():
    """Microsoft, 2026-12: several searches refused, reported healthy."""
    health.record("microsoft", ok=True, count=20)
    health.record("microsoft", ok=False, error="429 Client Error: Too Many Requests")
    health.record("microsoft", ok=True, count=8)
    health.record("amazon", ok=True, count=3)
    health.record("google", ok=False, error="boom")
    s = summary()
    assert s["microsoft"]["status"] == "partial" and s["microsoft"]["count"] == 28
    assert s["microsoft"]["error"].startswith("1 of 3 searches failed: 429")
    assert s["amazon"]["status"] == "ok" and s["google"]["status"] == "failed"
    saved = json.loads(health.FILE.read_text())["runs"][-1]["sources"]
    assert "tried" not in saved["amazon"] and saved["microsoft"]["failed"] == 1


def test_one_failed_company_makes_the_watch_partial_not_failed():
    health.record("indeed-watch:A", ok=True, count=2)
    health.record("indeed-watch:B", ok=False, error="x")
    (watch,) = summary().values()
    assert watch["status"] == "partial"
    assert notify.outages([watch]) == []


def test_runs_saved_before_the_counts_still_read():
    health.FILE.write_text(json.dumps({"runs": [{"date": "2026-12-15 13:17", "sources": {
        "microsoft": {"ok": True, "count": 28, "error": "429"}}}]}))
    assert health.summary()[0]["status"] == "ok"


def src(source, status, error=None):
    return {"source": source, "status": status, "error": error, "last_results": "2026-12-14", "count": 0}


@pytest.mark.parametrize("sources,down", [
    ([src("jobspy:indeed", "empty")], ["indeed"]),
    ([src("workday-cache", "failed")], ["workday-cache"]),
    ([{**src("workday-cache", "failed", "last fetched 41h ago"), "count": 1948}], []),
    ([src("workday-cache", "failed")] + [src(f"workday:b{i}", "failed") for i in range(5)], ["workday"]),
    ([src("indeed-watch (0/91 producing)", "empty")], ["indeed-watch"]),
    ([src(f"workday:b{i}", "failed") for i in range(5)], ["workday"]),
    ([src("workday:chirisa", "failed"), src("microsoft", "partial"),
      src("jobspy:indeed:modular data center", "empty")], []),
])
def test_only_a_lost_feed_is_an_outage(sources, down):
    assert notify.outages(sources) == down


def test_partial_sources_share_one_line():
    body = notify.build_digest([], health_summary=[
        src("microsoft", "partial", "3 of 7 searches failed: 429 Client Error"),
        src("workday:aep", "partial", "1 of 7 searches failed: 429"), src("greenhouse:x", "failed", "503")])
    assert "Partly checked: `microsoft` (3 of 7 searches failed), `workday:aep` (1 of 7 searches failed)" in body
    assert body.count("429") == 0 and "`greenhouse:x`: failed" in body


def test_a_block_with_one_error_among_empty_answers_is_still_an_outage():
    for n in range(7):
        health.record("jobspy:indeed", ok=True, count=0)
        health.record(f"indeed-watch:C{n}", ok=True, count=0)
    health.record("jobspy:indeed", ok=False, error="403")
    health.record("indeed-watch:X", ok=False, error="403")
    s = summary()
    assert s["jobspy:indeed"]["status"] == "empty" and "1 of 8" in s["jobspy:indeed"]["error"]
    assert set(notify.outages(list(s.values()))) == {"indeed", "indeed-watch"}


def test_the_watch_names_the_companies_that_errored():
    body = notify.build_digest([], health_summary=[
        src("indeed-watch (60/91 producing)", "partial", "2 companies errored: Tesla, Meta")])
    assert "Tesla, Meta" in body


def test_an_outage_mail_goes_once_a_day_and_does_not_hold_back_the_next_digest(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from src import state
    monkeypatch.setattr(state, "DIGEST_FILE", tmp_path / "digest.json")
    now = datetime(2026, 12, 16, 6, tzinfo=timezone.utc)
    state.mark_digest("2026-12-15T05:00:00Z")
    due = lambda at: notify.outage_due(health.summary(), at, 12)  # noqa: E731
    assert not due(now)
    health.record("jobspy:indeed", ok=True, count=0)
    health.save_run()
    assert due(now)
    state.mark_outage("2026-12-16T06:00:00Z")
    assert state.last_digest() == "2026-12-15T05:00:00Z"
    assert not due(now + timedelta(hours=2)) and due(now + timedelta(hours=20))


def test_a_failed_facet_set_makes_the_board_partial(monkeypatch):
    from src.sources import workday
    board = {"tenant": "flex", "host": "flex.wd1.myworkdayjobs.com", "site": "C", "company": "Flex",
             "facet_sets": [{"facets": {"a": ["1"]}}, {"facets": {"a": ["2"]}}]}

    class Resp:
        status_code = 200

        def __init__(self, bad):
            self.bad = bad

        def raise_for_status(self):
            if self.bad:
                raise RuntimeError("400")

        def json(self):
            return {"total": 1, "jobPostings": [{"title": "PM", "externalPath": "/job/X/PM_R1"}]}
    monkeypatch.setattr(workday, "request", lambda m, u, json=None, **k: Resp(json["appliedFacets"] == {"a": ["2"]}))
    workday.fetch_direct({"workday_boards": [board], "search_terms": []})
    assert health._current["workday:flex"]["failed"] == 1
    assert summary()["workday:flex"]["status"] == "partial"


def test_a_cut_source_with_mostly_on_topic_results_is_flagged_as_missing_roles():
    """NVIDIA, 2026-12-17: 7 of 8 Workday searches cut, 140 of 686 read,
    and a third of what was read on-topic. Nothing said so."""
    for i in range(8):
        health.searched("workday:nvidia", f"t{i}", 20, 98 if i else 10)
        health.searched("workday:jci", f"t{i}", 20, 300)
    health.record("workday:nvidia", ok=True, count=105)
    health.record("workday:jci", ok=True, count=87)
    health.record("workday:small", ok=True, count=10)
    health.relevant({"workday:nvidia": 37, "workday:jci": 8, "workday:small": 10})
    s = summary()
    assert s["workday:nvidia"]["missing"] == "35% of 105 on-topic; read 140 of 686"
    assert s["workday:jci"]["missing"] == "", "cut, but mostly off-topic"
    assert s["workday:small"]["missing"] == "", "on-topic, but nothing was cut"
    saved = json.loads(health.FILE.read_text())["runs"][-1]["sources"]
    assert saved["workday:nvidia"]["relevant"] == 37 and "relevant" not in saved["workday:small"]

    body = notify.build_digest([], health_summary=list(s.values()),
                               cut_searches=[x for x in s.values() if x.get("missing")])
    assert "searches cut short" in body and "`workday:nvidia`: 35% of 105 on-topic" in body
    assert "workday:jci" not in body.split("searches cut short")[1]
    assert "searches cut short" not in notify.build_digest([], health_summary=list(s.values()))


def test_relevant_postings_are_counted_by_source_label(monkeypatch):
    import importlib
    import types
    for name in ("jobspy", "pandas"):   # not installed in CI
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(scrape_jobs=None))
    main = importlib.import_module("src.main")
    from src.models import Job
    config = {"workday_boards": [{"host": "nvidia.wd5.myworkdayjobs.com", "tenant": "nvidia",
                                  "site": "X", "company": "NVIDIA"}],
              "career_sites": [{"provider": "eightfold", "company": "NVIDIA"},
                               {"provider": "phenom", "company": "Mission Co", "keep_all": True},
                               {"company": "Broken"}],
              "successfactors_boards": [{"company": "PG&E"}]}

    def job(source, company):
        return Job(title="t", company=company, location="US", url=f"https://x/{source}", source=source)

    kept = [job("workday", "NVIDIA"), job("workday", "NVIDIA"), job("eightfold", "NVIDIA"),
            job("successfactors", "PG&E"), job("google-careers", "Google"),
            job("indeed", "NVIDIA"), job("workday", "Someone else"), job("phenom", "Mission Co")]
    assert main.relevant_by_source(kept, config) == {
        "workday:nvidia": 2, "eightfold:NVIDIA": 1, "successfactors:PG&E": 1}


def test_dry_run_report_lists_scored_postings_with_bands(monkeypatch, tmp_path):
    import importlib
    import json as _json
    import types
    for name in ("jobspy", "pandas"):   # not installed in CI
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(scrape_jobs=None))
    main = importlib.import_module("src.main")
    from src.models import Job
    monkeypatch.setattr(main, "DRY_REPORT", tmp_path / "dry_run.json")
    new = Job(title="Director, Product Line Management", company="Flex", location="US",
              url="https://x/1", source="workday", description="")
    old = Job(title="VP Global Product", company="Eaton", location="US",
              url="https://x/2", source="indeed", description="")
    seen = {new.job_id: {"band": "strong", "score": 75, "rationale": "fit", "url": "https://x/1"},
            old.job_id: {"band": "strong", "score": 75, "rationale": "Stretch: fit", "url": "https://x/2"}}
    main.dry_report([new, old], {old.job_id: "weak"}, seen, {new.job_id}, {"screened": 3})
    d = _json.loads((tmp_path / "dry_run.json").read_text())
    assert d["bands"]["strong"] == 2 and d["screen"] == {"screened": 3}
    assert {(r["kind"], r["band_before"]) for r in d["scored"]} == {("new", None), ("re-score", "weak")}


def test_silent_watch_classes_each_zero_by_what_it_means():
    def run(**watch):
        sources = {f"{health.WATCH_PREFIX}{k}": v for k, v in watch.items()}
        sources["workday:own"] = {"ok": True, "count": 5}
        sources["workday:quiet"] = {"ok": True, "count": 0}
        return {"date": "2026-12-01 00:00", "sources": sources}
    zero, some = {"ok": True, "count": 0}, {"ok": True, "count": 3}
    runs = [run(Lone=zero, Owned=zero, Quiet=zero, Renamed=zero, Busy=some)
            for _ in range(health.SILENT_RUNS)]
    config = {"workday_boards": [
        {"host": "h", "tenant": "own", "site": "s", "company": "Owned"},
        {"host": "h", "tenant": "quiet", "site": "s", "company": "Quiet"}]}
    seen = {"1": {"company": "Renamed Holdings", "source": "greenhouse"}}
    got = {s["company"]: s["class"] for s in health.silent_watch(config, seen, runs)}
    assert got == {"Lone": "unverified", "Renamed": "name mismatch",
                   "Owned": "covered directly", "Quiet": "own site empty"}
    assert health.silent_watch(config, seen, runs[:-1]) == [], "too little history to judge"


# ---- chronic incidents ----------------------------------------------------

def _runs(*statuses, source="greenhouse:acme"):
    """One run per status: True ok, False failed, None not run."""
    return [{"date": f"2026-12-{10 + i:02d} 04:00",
             "sources": {} if ok is None else
             {source: {"ok": ok, "count": 5 if ok else 0, "error": None if ok else "boom"}}}
            for i, ok in enumerate(statuses)]


def test_chronic_needs_three_failed_runs_in_a_row():
    from src import health
    cfg = {"ats_boards": [{"provider": "greenhouse", "board": "acme", "company": "Acme"}]}
    assert health.chronic(cfg, _runs(True, False, False)) == []
    [s] = health.chronic(cfg, _runs(True, False, None, False, False))
    assert s["runs"] == 3 and s["since"] == "2026-12-11 04:00" and s["reached"] == "2026-12-14 04:00"
    assert s["company"] == "Acme" and s["last_ok"] == "2026-12-10 04:00" and not s["strategic"]
    assert s["last_results"] == "2026-12-10"
    assert health.chronic(cfg, _runs(False, False, False, True)) == []


def test_chronic_flags_strategic_employers_and_skips_the_indeed_watch():
    from src import health
    cfg = {"ats_boards": [{"provider": "greenhouse", "board": "acme", "company": "Acme"}],
           "tier1_employers": ["Acme"]}
    [s] = health.chronic(cfg, _runs(False, False, False))
    assert s["strategic"]
    assert health.chronic(cfg, _runs(False, False, False, source="indeed-watch:Acme")) == []


def test_chronic_digest_section():
    from src import notify
    body = notify.build_digest([], chronic=[{
        "source": "greenhouse:acme", "company": "Acme", "runs": 4, "since": "2026-12-11 04:00",
        "reached": "2026-12-13 04:00", "last_results": "2026-12-10",
        "error": "boom for url: https://x", "strategic": True}])
    assert "Sources failing run after run" in body and "★ `greenhouse:acme`: 4 runs since 2026-12-11" in body
    assert "https://x" not in body


def test_weekly_sections_go_out_once_per_iso_week(tmp_path, monkeypatch):
    """Not only on a Monday: a run delayed past midnight UTC skipped the week."""
    from src import state
    monkeypatch.setattr(state, "DIGEST_FILE", tmp_path / "digest.json")
    assert state.last_weekly() == ""
    state.mark_digest("2026-12-22T00:30:00Z")          # a Tuesday
    state.mark_weekly("2026-W52")
    state.mark_outage("2026-12-23T00:30:00Z")
    state.mark_digest("2026-12-24T00:30:00Z")
    assert state.last_weekly() == "2026-W52" and state.last_digest() == "2026-12-24T00:30:00Z"
