"""The Workday cache: fetched off GitHub's network, read by the daily run."""
from datetime import datetime, timedelta, timezone

import pytest

from src import expiry, health, workday_cache
from src.sources import workday

URL = "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/US-Remote/PM_R1"
JOB = {"title": "Product Manager", "company": "Acme", "location": "Remote", "url": URL,
       "source": "workday", "date_posted": "2026-11-27", "job_id": "ignored"}


class Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code}")


def cache(age_hours=1, **over):
    at = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    return {"fetched_at": at.isoformat(timespec="seconds"), "jobs": [JOB],
            "boards": {"workday:acme": {"ok": True, "count": 1, "error": None},
                       "workday:down": {"ok": False, "count": 0, "error": "429"}},
            "alive": {URL: False}, **over}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(workday, "_cache", {})
    monkeypatch.setattr(workday, "fetch_direct", lambda config: ["direct"])


def serve(monkeypatch, body, status=200):
    monkeypatch.setattr(workday.requests, "get", lambda url, **kw: Resp(body, status))


def test_no_cache_configured_fetches_directly():
    assert workday.fetch({}) == ["direct"]
    assert "workday-cache" not in health._current


def test_fresh_cache_supplies_postings_and_board_health(monkeypatch):
    serve(monkeypatch, cache())
    jobs = workday.fetch({"workday_cache_url": "https://x/cache.json"})
    assert [(j.title, j.url, j.date_posted) for j in jobs] == [("Product Manager", URL, "2026-11-27")]
    assert health._current["workday:acme"] == {"ok": True, "count": 1, "error": None}
    assert health._current["workday:down"]["ok"] is False
    assert health._current["workday-cache"]["ok"] is True


@pytest.mark.parametrize("body,status", [
    (cache(age_hours=workday.CACHE_MAX_AGE_HOURS + 1), 200),   # stale
    ({"fetched_at": "2026-11-28T00:00:00+00:00"}, 200),         # malformed
    (cache(jobs="oops"), 200),
    (cache(jobs=[{"title": "no other fields"}]), 200),
    (cache(alive=None), 200),
    (cache(boards={"workday:acme": "ok"}), 200),
    (cache(age_hours=-5), 200),                                 # dated in the future
    ({}, 404),
])
def test_unusable_cache_falls_back_and_is_recorded(monkeypatch, body, status):
    serve(monkeypatch, body, status)
    assert workday.fetch({"workday_cache_url": "https://x/cache.json"}) == ["direct"]
    assert health._current["workday-cache"]["ok"] is False
    assert workday.cached_alive(URL) is None


def test_liveness_probe_answers_from_the_cache(monkeypatch):
    serve(monkeypatch, cache())
    workday.fetch({"workday_cache_url": "https://x/cache.json"})
    monkeypatch.setattr(expiry, "workday_request",
                        lambda *a, **kw: pytest.fail("asked Workday despite a cached verdict"))
    assert expiry._workday_alive(URL) is False


def test_liveness_probe_asks_workday_for_a_url_the_cache_lacks(monkeypatch):
    serve(monkeypatch, cache())
    workday.fetch({"workday_cache_url": "https://x/cache.json"})
    monkeypatch.setattr(expiry, "workday_request", lambda *a, **kw: Resp({}, 200))
    assert expiry._workday_alive(URL.replace("PM_R1", "PM_R2")) is True


def test_probe_urls_cover_open_workday_records_and_indeed_apply_links():
    apply = "https://acme.wd1.myworkdayjobs.com/Careers/job/US/Eng_R9?source=Indeed"
    seen = {
        "a": {"source": "workday", "url": URL},
        "b": {"source": "workday", "url": URL.replace("R1", "R2"), "active": False},
        "c": {"source": "indeed", "url": "https://indeed.com/viewjob?jk=1",
              "apply_url": apply, "apply_url_own": True},
        "d": {"source": "indeed", "url": "https://indeed.com/viewjob?jk=2", "apply_url": apply},
        "e": {"source": "greenhouse", "url": "https://boards.greenhouse.io/x/jobs/1"},
    }
    assert workday_cache.probe_urls(seen) == [URL, expiry._workday_job_url(apply)]


def test_probe_keeps_only_definite_answers(monkeypatch):
    monkeypatch.setattr(workday_cache, "PROBE_GAP", 0)
    verdicts = {"https://a.wd1.myworkdayjobs.com/1": True, "https://a.wd1.myworkdayjobs.com/2": None,
                "https://b.wd1.myworkdayjobs.com/1": False}
    monkeypatch.setattr(expiry, "_workday_alive", lambda url: verdicts[url])
    assert workday_cache.probe(list(verdicts)) == {
        "https://a.wd1.myworkdayjobs.com/1": True, "https://b.wd1.myworkdayjobs.com/1": False}


def test_a_configured_board_the_cache_lacks_is_recorded_as_failed(monkeypatch):
    serve(monkeypatch, cache())
    workday.fetch({"workday_cache_url": "https://x/cache.json",
                   "workday_boards": [{"tenant": "acme"}, {"tenant": "newco"}]})
    assert health._current["workday:newco"]["ok"] is False
    assert health._current["workday:acme"]["ok"] is True


def test_a_refused_fetch_writes_nothing(monkeypatch):
    def refused(config):
        health.record("workday:a", ok=False, error="429")
        health.record("workday:b", ok=False, error="429")
        health.record("workday:c", ok=True, count=3)
        return []
    monkeypatch.setattr(workday_cache, "_raw", lambda repo, path: {})
    monkeypatch.setattr(workday, "fetch_direct", refused)
    with pytest.raises(RuntimeError, match="1 of 3 boards"):
        workday_cache.build("owner/repo")
