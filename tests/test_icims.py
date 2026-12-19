import pytest
"""iCIMS careers-site provider, offline: the search page's job links and the
job page's schema.org JobPosting."""
import json

from src.sources import career_sites

SEARCH = """<div class="iCIMS_JobsTable">
<a class="iCIMS_Anchor" href="https://careers-delta-americas.icims.com/jobs/1348/technical-product-manager-%e2%80%93-sst/job?in_iframe=1" title="1348 - Technical Product Manager">x</a>
<a href="/jobs/1359/director-microgrid/job?mode=job&amp;iis=Job+Board">y</a>
<a href="https://careers-delta-americas.icims.com/jobs/1348/technical-product-manager-%e2%80%93-sst/job?in_iframe=1">again</a>
<a href="/jobs/search?pr=1">next</a></div>"""

PAGE = """<html><script type="application/ld+json">""" + json.dumps({
    "@context": "http://schema.org", "@type": "JobPosting",
    "title": "Technical Product Manager – Solid-State Transformer",
    "description": "<p>Own the SST roadmap. $150,000 - $190,000</p>",
    "datePosted": "2026-12-10T00:00:00",
    "jobLocation": [{"@type": "Place", "address": {"addressLocality": "Morrisville",
                                                    "addressRegion": "NC", "addressCountry": "US"}}],
}) + "</script></html>"


class Resp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def test_icims_search_and_job_pages(monkeypatch):
    calls = []

    def get(url, params=None, **kw):
        calls.append((url, params))
        return Resp(SEARCH if url.endswith("/jobs/search") else PAGE)
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    entry = {"provider": "icims", "company": "Delta Electronics Americas",
             "base": "https://careers-delta-americas.icims.com"}
    jobs = career_sites.fetch_icims(entry, ["product manager"])
    urls = sorted(j.url for j in jobs)
    assert urls == ["https://careers-delta-americas.icims.com/jobs/1348/technical-product-manager-%e2%80%93-sst/job",
                    "https://careers-delta-americas.icims.com/jobs/1359/director-microgrid/job"]
    j = jobs[0]
    assert j.title.startswith("Technical Product Manager") and j.location == "Morrisville, NC, US"
    assert "SST roadmap" in j.description and j.source == "icims" and j.date_posted == "2026-12-10"
    search = [p for u, p in calls if u.endswith("/jobs/search")]
    assert search[0]["searchKeyword"] == "product manager" and len(search) == 1, "a short page ends the term"


def test_avature_keeps_us_postings_and_reads_every_term(monkeypatch):
    def search_page(term):
        n = 1 if term == "a" else 2
        return "".join(f'<a href="/en_US/jobs/FolderDetail/Role-{term}-{i}/{n}{i:03d}">x</a>'
                       for i in range(20))

    def get(url, params=None, **kw):
        if url.endswith("/SearchJobs/"):
            return Resp(search_page(params["search"]) if params["jobOffset"] == 0 else "")
        place = "Erlangen, Germany" if url.endswith("000") else "Orlando, FL 32826"
        return Resp(f"<html><body><header>United States | Deutschland</header>"
                    f"<div>Location: {place}  </div><p>Grid stuff</p></body></html>")
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    entry = {"provider": "avature", "company": "Siemens Energy",
             "base": "https://jobs.siemens-energy.com", "country": "US"}
    jobs = career_sites.fetch_avature(entry, ["a", "b"])
    per_term = career_sites.AVATURE_PER_TERM
    assert len(jobs) == 2 * per_term, "a non-US posting does not use up a term's share"
    assert all(j.location == "Orlando, FL 32826" for j in jobs)


def test_us_place_pattern():
    us = ["San Jose, CA, US", "Austin, Texas", "Andover, Massachusetts, United States",
          "U.S. Remote", "Raleigh, NC 27601", "US-NC-Morrisville", "Houston, TX", "Charlotte, NC"]
    other = ["Erlangen, Germany", "Berlin, DE", "Mumbai, IN", "Toronto, ON, CA", "Toronto, ON",
             "Tbilisi, Georgia"]
    assert all(career_sites._US_PLACE.search(p) for p in us)
    assert not any(career_sites._US_PLACE.search(p) for p in other)


def test_odd_json_ld_and_country_filter_on_icims(monkeypatch):
    pages = {
        "1": {"@type": "JobPosting", "title": "PM Power", "jobLocation": "Fremont, CA"},
        "2": {"@type": "JobPosting", "title": "PM Power MX",
              "jobLocation": {"address": {"addressLocality": "Tijuana", "addressCountry": "MX"}}},
        "3": {"@type": "JobPosting", "title": "PM Grid",
              "jobLocation": [{"address": "Plano, TX"}, None]},
    }
    links = "".join(f'<a href="/jobs/{i}/role-{i}/job">x</a>' for i in pages)

    def get(url, params=None, **kw):
        if url.endswith("/jobs/search"):
            return Resp(links)
        pid = url.split("/jobs/")[1].split("/")[0]
        return Resp('<script type="application/ld+json">' + json.dumps(pages[pid]) + "</script>")
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    entry = {"provider": "icims", "company": "Delta", "base": "https://x.icims.com", "country": "US"}
    jobs = career_sites.fetch_icims(entry, ["power"])
    assert sorted(j.title for j in jobs) == ["PM Grid", "PM Power"]


def test_a_site_that_refuses_every_job_page_fails(monkeypatch):
    links = "".join(f'<a href="/jobs/{i}/role/job">x</a>' for i in range(5))

    def get(url, params=None, **kw):
        if url.endswith("/jobs/search"):
            return Resp(links)
        raise career_sites.requests.HTTPError("403")
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    entry = {"provider": "icims", "company": "Delta", "base": "https://x.icims.com"}
    with pytest.raises(RuntimeError):
        career_sites.fetch_icims(entry, ["power"])


def test_removed_icims_and_avature_pages_close(monkeypatch):
    from src import expiry

    class R:
        def __init__(self, code, url, text=""):
            self.status_code, self.url, self.text = code, url, text
    live = "https://x.icims.com/jobs/1348/pm/job"
    answers = {
        "live": R(200, live, "<h1>Product Manager</h1>"),
        "notice": R(200, live, "Sorry, this job is no longer available."),
        "redirect": R(200, "https://x.icims.com/jobs/search?ss=1", "Search jobs"),
        "gone": R(404, live),
        "error": R(503, live),
    }
    for case, want in (("live", True), ("notice", False), ("redirect", False),
                       ("gone", False), ("error", None)):
        monkeypatch.setattr(expiry.requests, "get", lambda *a, _r=answers[case], **k: _r)
        assert expiry.PROBES["icims"]({"url": live}) is want, case
    monkeypatch.setattr(expiry.requests, "get",
                        lambda *a, **k: R(200, "https://j.com/en_US/jobs/SearchJobs/"))
    assert expiry.PROBES["avature"]({"url": "https://j.com/en_US/jobs/FolderDetail/PM/7731"}) is False
