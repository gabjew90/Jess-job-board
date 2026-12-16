"""Source health: partial failures, and what a quiet day still reports."""
import json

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
