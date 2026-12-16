"""A search that fails must not throw away what the other searches found."""
import pytest
import requests

from src import health, state
from src.models import Job
from src.sources import career_sites, searches, successfactors


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._data = status, data or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self._data


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(health, "FILE", tmp_path / "health.json")
    for m in (career_sites, successfactors):
        monkeypatch.setattr(m.time, "sleep", lambda s: None)


def status(source):
    health.save_run()
    return next(s for s in health.summary() if s["source"] == source)


NVIDIA = {"provider": "eightfold", "company": "NVIDIA", "base": "https://jobs.nvidia.com", "domain": "nvidia.com"}


def eightfold(monkeypatch, answer):
    """Runs the NVIDIA fetch; `answer(term, start)` is an HTTP status or a
    list of ids. Returns (jobs, the search requests, the detail requests)."""
    asked, details = [], []

    def get(url, params=None, **kw):
        if "position_details" in url:
            details.append(params["position_id"])
            return Resp(data={"data": {"jobDescription": "power"}})
        asked.append((params["query"], params["start"]))
        got = answer(*asked[-1])
        if isinstance(got, int):
            return Resp(status=got)
        return Resp(data={"data": {"count": len(got), "positions": [
            {"id": i, "name": f"Role {i}", "locations": ["US, CA, Santa Clara"]} for i in got]}})

    monkeypatch.setattr(career_sites.requests, "get", get)
    jobs = career_sites.fetch({"career_sites": [NVIDIA], "search_terms": ["a", "b", "c", "d"]})
    return jobs, asked, details


def test_a_refusal_keeps_the_searches_before_it_and_ends_the_requests(monkeypatch):
    """NVIDIA, 2026-12-16: two searches answered, the third was refused, and
    the run reported no postings."""
    jobs, asked, details = eightfold(monkeypatch, lambda t, s: 429 if t == "c" else [t])
    assert [j.title for j in jobs] == ["Role a", "Role b"]
    assert [t for t, _ in asked] == ["a", "b", "c"] and details == [], "asked again after a refusal"
    s = status("eightfold:NVIDIA")
    assert s["status"] == "partial" and s["count"] == 2
    assert s["error"].startswith("2 of 4 searches failed: 429")


def test_a_refused_second_page_keeps_the_first(monkeypatch):
    jobs, _, _ = eightfold(monkeypatch, lambda t, s: 429 if s else list(range(10)))
    assert len(jobs) == 10
    s = status("eightfold:NVIDIA")
    assert s["status"] == "partial" and s["error"].startswith("4 of 4 searches failed")


def test_an_error_that_is_not_a_refusal_costs_one_search(monkeypatch):
    jobs, _, details = eightfold(monkeypatch, lambda t, s: 500 if t == "b" else [t])
    assert [j.title for j in jobs] == ["Role a", "Role c", "Role d"] and len(details) == 3
    assert status("eightfold:NVIDIA")["error"].startswith("1 of 4 searches failed")


def test_two_errors_in_a_row_end_the_searching(monkeypatch):
    jobs, asked, _ = eightfold(monkeypatch, lambda t, s: [t] if t == "a" else 500)
    assert [j.title for j in jobs] == ["Role a"] and [t for t, _ in asked] == ["a", "b", "c"]
    assert status("eightfold:NVIDIA")["error"].startswith("3 of 4 searches failed")


def test_a_site_that_found_nothing_and_failed_is_failed_not_partial(monkeypatch):
    jobs, _, _ = eightfold(monkeypatch, lambda t, s: [] if t == "a" else 429)
    assert jobs == [] and status("eightfold:NVIDIA")["status"] == "failed"


def test_a_clean_run_is_still_ok(monkeypatch):
    jobs, _, details = eightfold(monkeypatch, lambda t, s: [t])
    assert len(jobs) == len(details) == 4 and status("eightfold:NVIDIA")["status"] == "ok"


ROW = [("/job/x/1/", "Grid Manager", "Oakland, CA", "")]


def provider_get(provider, refused):
    """A site with one posting per search that refuses the term `refused`."""
    def get(url, params=None, **kw):
        term = (params or {}).get("keywords") or (params or {}).get("keyword") or (params or {}).get("q")
        if term == refused:
            return Resp(status=429)
        r = Resp(data={"jobs": [{"data": {"title": "Grid Manager", "req_id": term}}], "totalCount": 1,
                       "content": [{"id": term, "name": "Grid Manager"}], "totalFound": 1})
        r.text = term or ""
        return r
    return get


@pytest.mark.parametrize("provider", ["jibe", "smartrecruiters", "paradox", "phenom", "successfactors"])
def test_every_search_site_keeps_what_it_found(monkeypatch, provider):
    monkeypatch.setattr(requests, "get", provider_get(provider, "b"))
    job = {"title": "Grid Manager", "originalURL": "x", "jobId": "1", "cityState": "Oakland, CA"}
    monkeypatch.setattr(career_sites, "_embedded_json", lambda text, key: (
        {"jobSearch": {"jobs": [job], "totalJob": 1}} if "PRELOAD" in key
        else {"status": 200, "totalHits": 1, "data": {"jobs": [job]}}))
    monkeypatch.setattr(successfactors, "parse_rows", lambda text: ROW)
    monkeypatch.setattr(successfactors, "_description", lambda url: "")
    terms = ["a", "b", "c"]
    if provider == "successfactors":
        jobs = successfactors.fetch({"successfactors_boards": [{"company": "X", "base": "https://x"}],
                                     "search_terms": terms})
    else:
        jobs = career_sites.fetch({"search_terms": terms, "career_sites": [
            {"provider": provider, "company": "X", "base": "https://x", "company_id": "X"}]})
    assert len(jobs) == 1
    s = status(f"{provider}:X")
    assert s["status"] == "partial" and s["error"].startswith("2 of 3 searches failed")


def test_each_term_raises_the_first_error_when_nothing_was_found():
    def search(term):
        raise ValueError(term)
    with pytest.raises(ValueError, match="a"):
        searches.each_term("x", ["a", "b"], search, {})
    assert health._current == {}


def test_a_refusal_is_named_even_after_another_error(monkeypatch):
    eightfold(monkeypatch, lambda t, s: {"a": ["a"], "b": 500, "c": ["c"], "d": 429}[t])
    assert "429" in status("eightfold:NVIDIA")["error"]


def role(**kw):
    return Job(**{"title": "Grid Manager", "company": "NVIDIA", "location": "US", "source": "eightfold",
                  "url": "https://jobs.nvidia.com/careers/job/893391", "description": "", **kw})


def test_a_title_only_score_is_made_again_once_the_description_is_read():
    rec = {"band": "misfit", "score": 15, "active": False, "lowscore": True}
    state.note_scored(rec, read_description=False)
    seen = {"x": rec}
    assert state.rescore_due(seen, set(), lambda jid: "") == [], "nothing to read yet"
    assert state.rescore_due(seen, set(), lambda jid: "power") == ["x"]
    rec.update(band="strong", score=75, active=True, lowscore=False)
    state.note_scored(rec, read_description=True)
    state.announce_raised(seen, {"x": "misfit"})
    assert "rescore" not in rec and rec["digest_unrated"]
    assert state.rescore_due(seen, set(), lambda jid: "power") == []


@pytest.mark.parametrize("over", [{"active": False}, {"hidden": True}, {"applied": "2026-12-01"},
                                  {"scoring_fingerprint": {"owner": True}}])
def test_closed_hidden_applied_and_owner_rated_records_are_not_scored_again(over):
    seen = {"x": {"band": "weak", "score": 35, "rescore": "why", **over}}
    assert state.rescore_due(seen, set(), lambda jid: "power") == []


def test_only_a_role_that_became_a_good_fit_is_announced():
    seen = {"capped": {"band": "possible"}, "kept": {"band": "strong"}, "gone": {"band": "top", "active": False}}
    state.announce_raised(seen, {"capped": "weak", "kept": "top", "gone": "weak"})
    assert not any(r.get("digest_unrated") for r in seen.values())


def test_a_posting_without_its_description_does_not_blank_the_work_mode():
    job = role()
    seen = {job.job_id: {"title": job.title, "company": job.company, "location": "US", "url": job.url,
                         "source": "eightfold", "work_mode": "remote", "work_mode_by": "fetch"}}
    state.split_new([job], seen)
    assert seen[job.job_id]["work_mode"] == "remote"
    state.split_new([role(description="On site.")], seen)
    assert seen[job.job_id]["work_mode"] == ""
    # Paradox never sends a description: its empty mode is an answer.
    gone = role(source="paradox")
    seen[job.job_id].update(source="paradox", work_mode="remote", work_mode_by="fetch")
    state.split_new([gone], seen)
    assert seen[job.job_id]["work_mode"] == ""
