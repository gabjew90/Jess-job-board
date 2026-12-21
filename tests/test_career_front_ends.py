"""Employers' own career sites in front of Workday: Eightfold, Paradox, Phenom."""
import json

import pytest
from unittest import mock

from src import expiry
from src.sources import career_sites


class Resp:
    def __init__(self, body=None, text="", status=200):
        self.body, self.text, self.status_code = body, text, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)


def test_eightfold_reads_positions_and_descriptions(monkeypatch):
    calls = []

    def get(url, params=None, **kw):
        calls.append((url, params))
        if url.endswith("/search"):
            return Resp({"data": {"positions": [
                {"id": 7, "name": "Product Manager, AI Factory", "locations": ["US, CA, Santa Clara", "US, TX, Austin"],
                 "postedTs": 1795564800, "workLocationOption": "hybrid"}]}})
        return Resp({"data": {"jobDescription": "<p>Lead the <b>power</b> roadmap. $200,000 - $250,000 a year</p>"}})
    monkeypatch.setattr(career_sites.requests, "get", get)
    jobs = career_sites.fetch_eightfold(
        {"company": "NVIDIA", "base": "https://jobs.nvidia.com/", "domain": "nvidia.com"}, ["a", "b"])
    assert len(jobs) == 1                      # the same position under both terms
    job = jobs[0]
    assert (job.title, job.company, job.source) == ("Product Manager, AI Factory", "NVIDIA", "eightfold")
    assert job.location == "US, CA, Santa Clara (+1 more)"
    assert job.url == "https://jobs.nvidia.com/careers/job/7?domain=nvidia.com"
    assert job.date_posted == "2026-11-25" and job.work_mode == "hybrid"
    assert "power roadmap" in job.description and "<" not in job.description
    assert sum(1 for url, _ in calls if url.endswith("position_details")) == 1


def test_eightfold_stops_asking_for_descriptions_once_refused(monkeypatch):
    details = []

    def get(url, params=None, **kw):
        if url.endswith("/search"):
            return Resp({"data": {"positions": [{"id": i, "name": f"Role {i}"} for i in range(3)]}})
        details.append(params["position_id"])
        return Resp({}, status=429)
    monkeypatch.setattr(career_sites.requests, "get", get)
    jobs = career_sites.fetch_eightfold({"company": "HP", "base": "https://apply.hp.com", "domain": "hp.com"}, ["a"])
    assert len(jobs) == 3 and len(details) == 1
    assert all(j.description == "" for j in jobs)


def paradox_page(jobs, total=None):
    return ("<script>window.__PRELOAD_STATE__ = "
            + json.dumps({"jobSearch": {"totalJob": len(jobs) if total is None else total, "jobs": jobs}})
            + ";</script><p>}</p>")


def test_paradox_reads_the_embedded_results_and_keeps_one_country(monkeypatch):
    us = {"cityStateAbbr": "Schenectady, NY", "countryAbbr": "US"}
    it = {"cityStateAbbr": "Genoa, Liguria", "countryAbbr": "IT"}
    page = paradox_page([
        {"title": "Product Manager", "locations": [it, us], "originalURL": "product-manager/job/R1"},
        {"title": "Control Engineer", "locations": [it], "originalURL": "control-engineer/job/R2"},
        {"title": "Remote Analyst", "locations": [us], "isRemote": True, "originalURL": "/remote-analyst/job/R3"}])
    seen = []

    def get(url, params=None, **kw):
        seen.append((url, params))
        return Resp(text=page)
    monkeypatch.setattr(career_sites.requests, "get", get)
    entry = {"company": "GE Vernova", "base": "https://careers.gevernova.com", "country": "US"}
    jobs = career_sites.fetch_paradox(entry, ["product manager"])
    assert seen == [("https://careers.gevernova.com/jobs", {"keyword": "product manager"})]
    assert [(j.title, j.location, j.url) for j in jobs] == [
        ("Product Manager", "Schenectady, NY, US", "https://careers.gevernova.com/product-manager/job/R1"),
        ("Remote Analyst", "Schenectady, NY, US", "https://careers.gevernova.com/remote-analyst/job/R3")]
    assert jobs[1].work_mode == "remote" and jobs[0].source == "paradox"
    assert len(career_sites.fetch_paradox({**entry, "country": None}, ["x"])) == 3


def paradox_run(monkeypatch, entry, pages):
    urls = []

    def get(url, params=None, **kw):
        urls.append(url.rsplit("/jobs", 1)[1])
        return Resp(text=pages[len(urls) - 1])
    monkeypatch.setattr(career_sites.requests, "get", get)
    return career_sites.fetch_paradox({"company": "Xcel Energy", "base": "https://jobs.xcelenergy.com", **entry},
                                      ["a"]), urls


def rows(n, country="US", start=0):
    return [{"title": f"Role {start + i}", "locations": [{"cityStateAbbr": "Denver, CO", "countryAbbr": country}],
             "originalURL": f"r/job/{start + i}"} for i in range(n)]


def test_paradox_stops_at_the_sites_own_total(monkeypatch):
    # A page past the end answers with the whole unfiltered list.
    jobs, urls = paradox_run(monkeypatch, {}, [paradox_page(rows(10), total=10)])
    assert urls == [""] and len(jobs) == 10
    jobs, urls = paradox_run(monkeypatch, {}, [paradox_page(rows(10), total=50),
                                               paradox_page(rows(10, start=10), total=50)])
    assert urls == ["", "/page/2"] and len(jobs) == 20


def test_paradox_reads_further_when_a_country_is_a_small_share(monkeypatch):
    mixed = [paradox_page(rows(4, start=10 * n) + rows(6, "SE", start=100 * (n + 1)), total=900) for n in range(8)]
    jobs, urls = paradox_run(monkeypatch, {"country": "US"}, mixed)
    assert len(urls) == 5 and len(jobs) == 20            # 4 a page until 20 are in hand
    foreign = [paradox_page(rows(10, "SE", start=10 * n), total=900) for n in range(8)]
    jobs, urls = paradox_run(monkeypatch, {"country": "US"}, foreign)
    assert len(urls) == career_sites.PARADOX_MAX_PAGES and jobs == []


def test_a_page_without_the_embedded_results_fails_loudly(monkeypatch):
    monkeypatch.setattr(career_sites.requests, "get", lambda url, **kw: Resp(text="<html>challenge</html>"))
    with pytest.raises(ValueError, match="__PRELOAD_STATE__"):
        career_sites.fetch_paradox({"company": "Hitachi", "base": "https://careers.hitachi.com"}, ["a"])


def phenom_page(jobs):
    return ('<script>var phApp = {"ddo": {"eagerLoadRefineSearch": '
            + json.dumps({"status": 200, "totalHits": len(jobs), "data": {"jobs": jobs}}) + "}};</script>")


def test_phenom_reads_jobs_with_either_country_convention(monkeypatch):
    usa = "United States of America"
    page = phenom_page([
        {"title": "Director, Power", "jobId": "R1", "cityState": "Irving, Texas", "country": usa,
         "multi_location": ["Irving, Texas", "Overland Park, Kansas"], "postedDate": "2026-11-18T00:00:00.000+0000",
         "descriptionTeaser": "Lead power delivery."},
        {"title": "Analyst", "jobId": "JR2", "cityState": "Bartlesville, Oklahoma", "country": usa},
        {"title": "Global PM", "jobId": "JR3", "country": "Germany",
         "multi_location": ["Mannheim, Germany", f"Remote, {usa}"]},
        {"title": "Vertrieb", "jobId": "JR4", "cityState": "Mannheim", "country": "Germany"}])
    monkeypatch.setattr(career_sites.requests, "get", lambda url, **kw: Resp(text=page))
    jobs = career_sites.fetch_phenom(
        {"company": "QTS", "base": "https://careers.qtsdatacenters.com/us/en", "country": usa}, ["director"])
    assert [(j.title, j.location) for j in jobs] == [
        ("Director, Power", "Irving, Texas (+1 more)"),
        ("Analyst", f"Bartlesville, Oklahoma, {usa}"),
        ("Global PM", f"Remote, {usa}")]
    assert jobs[0].url == "https://careers.qtsdatacenters.com/us/en/job/R1"
    assert (jobs[0].date_posted, jobs[0].description, jobs[0].source) == ("2026-11-18", "Lead power delivery.", "phenom")


@pytest.mark.parametrize("status,verdict", [(200, True), (404, False), (410, False), (429, None)])
def test_removed_postings_answer_404_or_410(monkeypatch, status, verdict):
    asked = []

    def get(url, **kw):
        asked.append(url)
        return Resp(status=status)
    monkeypatch.setattr(expiry.requests, "get", get)
    assert expiry.PROBES["phenom"]({"url": "https://careers.abb/global/en/job/JR1"}) is verdict
    assert expiry.PROBES["paradox"]({"url": "https://careers.gevernova.com/x/job/R1"}) is verdict
    assert expiry.PROBES["eightfold"]({"url": "https://jobs.nvidia.com/careers/job/7?domain=nvidia.com"}) is verdict
    assert asked[-1] == "https://jobs.nvidia.com/api/pcsx/position_details?position_id=7&domain=nvidia.com"
    assert expiry.PROBES["eightfold"]({"url": "https://example.com/other"}) is None


def eightfold(monkeypatch, positions, detail=lambda pid: Resp({"data": {"jobDescription": "text"}}), **entry):
    def get(url, params=None, **kw):
        if url.endswith("/search"):
            return Resp({"data": {"positions": positions}})
        return detail(params["position_id"])
    monkeypatch.setattr(career_sites.requests, "get", get)
    return career_sites.fetch_eightfold(
        {"company": "NVIDIA", "base": "https://jobs.nvidia.com", "domain": "nvidia.com", **entry}, ["a"])


def test_eightfold_work_mode_is_one_the_board_knows(monkeypatch):
    jobs = eightfold(monkeypatch, [{"id": 1, "name": "A", "workLocationOption": "remote_local"},
                                   {"id": 2, "name": "B", "workLocationOption": "onsite"},
                                   {"id": 3, "name": "C", "workLocationOption": "something_new"}])
    assert [j.work_mode for j in jobs] == ["remote", "onsite", ""]


def test_eightfold_keeps_positions_when_a_description_request_breaks(monkeypatch):
    def broken(pid):
        raise career_sites.requests.ConnectionError("reset")
    jobs = eightfold(monkeypatch, [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}], detail=broken)
    assert [j.title for j in jobs] == ["A", "B"] and all(not j.description for j in jobs)


def test_eightfold_reads_the_date_field_the_entry_names(monkeypatch):
    pos = [{"id": 1, "name": "A", "postedTs": 1795564800, "creationTs": 1786579200}]
    assert eightfold(monkeypatch, pos)[0].date_posted == "2026-11-25"
    assert eightfold(monkeypatch, pos, date_field="creationTs")[0].date_posted == "2026-08-13"


def test_eightfold_shows_the_searched_countrys_site_first(monkeypatch):
    jobs = eightfold(monkeypatch, [
        {"id": 1, "name": "A", "locations": ["Sant Cugat del Valles, Barcelona, Spain",
                                             "Spring, Texas, United States of America"]},
        {"id": 2, "name": "B", "locations": ["India, Bengaluru", "US, CA, Santa Clara", "US, CA, Santa Clara"]}])
    assert [j.location for j in jobs] == ["Spring, Texas, United States of America (+1 more)",
                                          "US, CA, Santa Clara (+1 more)"]


def test_a_repeated_place_is_counted_once():
    assert career_sites._first_plus(["Cary, NC"] * 26) == "Cary, NC"
    assert career_sites._first_plus(["Cary, NC", "", "Cary, NC", "Austin, TX"]) == "Cary, NC (+1 more)"


def test_a_phenom_page_without_results_data_fails_loudly(monkeypatch):
    page = '<script>{"eagerLoadRefineSearch": {"status": 500}}; x = ["eagerLoadRefineSearch", "y"]</script>'
    monkeypatch.setattr(career_sites.requests, "get", lambda url, **kw: Resp(text=page))
    with pytest.raises(ValueError, match="status 500"):
        career_sites.fetch_phenom({"company": "ABB", "base": "https://careers.abb/global/en"}, ["a"])
    monkeypatch.setattr(career_sites.requests, "get",
                        lambda url, **kw: Resp(text='x = ["eagerLoadRefineSearch", "y"]'))
    with pytest.raises(ValueError):
        career_sites.fetch_phenom({"company": "ABB", "base": "https://careers.abb/global/en"}, ["a"])


def test_an_employers_own_site_reopens_a_closed_record_once():
    from src import state
    from src.models import Job
    job = Job("Solution Architect", "GE Vernova", "Atlanta, GA, US", "https://careers.gevernova.com/x/job/R1", "paradox")
    rec = {"active": False, "closed": "2026-10-31", "title": job.title, "company": job.company}
    assert state._reopen(rec, job) is True and rec["active"] is True
    rec.update(active=False, closed="2026-11-10")
    assert state._reopen(rec, job) is False                 # it cannot flap
    indeed = Job(job.title, job.company, job.location, "https://indeed.com/viewjob?jk=1", "indeed")
    assert state._reopen({"active": False, "closed": "2026-10-31"}, indeed) is False


def test_pay_with_the_currency_after_the_figure():
    from src.util import extract_pay
    assert extract_pay("The base salary range is 240,000 USD - 442,000 USD for Level 5.") == "$240,000–$442,000"
    assert extract_pay("Ships 100,000 USD of product") == ""


def test_eightfold_pages_read_deeper_for_one_employer(monkeypatch):
    starts = []

    def get(url, **kw):
        params = kw.get("params") or {}
        if url.endswith("/search"):
            starts.append(params["start"])
            body = {"data": {"count": 100, "positions": [
                {"id": params["start"] + i, "name": f"Role {params['start'] + i}"} for i in range(10)]}}
        else:
            body = {"data": {"jobDescription": ""}}
        r = mock.Mock(status_code=200)
        r.json.return_value = body
        r.raise_for_status = lambda: None
        return r

    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    entry = {"company": "NVIDIA", "base": "https://jobs.nvidia.com", "domain": "nvidia.com"}
    assert len(career_sites.fetch_eightfold({**entry, "pages": 4}, ["a"])) == 40
    assert starts == [0, 10, 20, 30]
    starts.clear()
    career_sites.fetch_eightfold(entry, ["a"])
    assert starts == [0, 10]


def test_eightfold_descriptions_stopping_shows_as_partial(monkeypatch):
    from src import health

    def get(url, **kw):
        r = mock.Mock(status_code=200 if url.endswith("/search") else 429)
        r.json.return_value = {"data": {"count": 2, "positions": [
            {"id": 1, "name": "A"}, {"id": 2, "name": "B"}]}}
        r.raise_for_status = lambda: None
        return r

    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    jobs = career_sites.fetch_eightfold(
        {"provider": "eightfold", "company": "NVIDIA", "base": "https://jobs.nvidia.com",
         "domain": "nvidia.com"}, ["a"])
    entry = health._current["eightfold:NVIDIA"]
    assert len(jobs) == 2 and entry["failed"] == 1 and "descriptions stopped" in entry["error"]


def refusing_eightfold(monkeypatch, refusals):
    """An Eightfold site that refuses the first `refusals` searches."""
    import requests as rq
    searches, waits = [], []

    class Refused(Resp):
        def raise_for_status(self):
            raise rq.HTTPError("429 Too Many Requests", response=self)

    def get(url, params=None, **kw):
        if url.endswith("/search"):
            searches.append(params["query"])
            if len(searches) <= refusals:
                return Refused(status=429)
            return Resp({"data": {"positions": [{"id": len(searches), "name": f"Role {len(searches)}"}]}})
        return Resp({"data": {"jobDescription": "text"}})
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", waits.append)
    entry = {"company": "NVIDIA", "base": "https://jobs.nvidia.com", "domain": "nvidia.com"}
    return (lambda: career_sites.fetch_eightfold(entry, ["a", "b"])), searches, waits


def test_eightfold_waits_out_a_refused_first_search_once(monkeypatch):
    fetch, searches, waits = refusing_eightfold(monkeypatch, 1)
    assert len(fetch()) == 2
    assert searches == ["a", "a", "b"]
    assert waits.count(career_sites.EIGHTFOLD_RETRY_WAIT) == 1


def test_eightfold_refused_again_after_the_wait_gives_up(monkeypatch):
    fetch, searches, waits = refusing_eightfold(monkeypatch, 2)
    with pytest.raises(Exception, match="429"):
        fetch()
    assert searches == ["a", "a"]              # no third ask, no next term
    assert waits.count(career_sites.EIGHTFOLD_RETRY_WAIT) == 1
