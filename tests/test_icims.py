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
        if url.endswith("/Jobs"):
            assert params["29454"] == "1899100", "the site's own filters are passed on"
            return Resp(search_page(params["search"]) if params["folderOffset"] == 0 else "")
        place = "Erlangen, Germany" if url.endswith("000") else "Orlando, FL 32826"
        return Resp(f"<html><body><header>United States | Deutschland</header>"
                    f"<div>Location: {place}  </div><p>Grid stuff</p></body></html>")
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    entry = {"provider": "avature", "company": "Siemens Energy",
             "base": "https://jobs.siemens-energy.com", "country": "US", "params": {"29454": "1899100"}}
    jobs = career_sites.fetch_avature(entry, ["a", "b"])
    per_term = career_sites.AVATURE_PER_TERM
    assert len(jobs) == 2 * per_term, "a non-US posting does not use up a term's share"
    assert all(j.location == "Orlando, FL 32826" for j in jobs)


def test_avature_place_and_text_from_live_layout():
    field = ('<div class="article__content__view__field {}">\n  <div class="article__content__view__field__value">'
             '\n {} \n</div>\n</div>')
    page = (field.format("posting-location", "United States") + field.format("posting-location", "Florida")
            + field.format("posting-location", "Orlando") + field.format("field--rich-text", "<p>Lead the 8000H fleet.</p>"))
    assert career_sites._avature_place(page) == "Orlando, Florida, United States"
    assert career_sites._avature_text(page) == "Lead the 8000H fleet."
    assert career_sites._avature_place("<p>no fields</p>") == ""
    nested = field.format("field--rich-text", "<div><p>Intro</p></div><div><p>Pay $150,000 - $190,000</p></div>")
    assert "$190,000" in career_sites._avature_text(nested + "</article>"), "a value with its own divs is read whole"
    tail = '<div class="apply">Apply now</div><div class="similar">Similar job: Pay $300,000 Berlin</div>'
    assert career_sites._avature_text(nested + tail).endswith("$190,000"), "text after the field is not the field's"
    more = ('<div class="article__content__view__field additional-posting-locations">'
            '<div class="article__content__view__field__value"><ul class="MultipleDataSetFields">'
            '<li><span class="MultipleDataSetFieldValue">United States</span></li>'
            '<li><span class="MultipleDataSetFieldValue">Texas</span></li>'
            '<li><span class="MultipleDataSetFieldValue">Houston</span></li></ul></div></div>')
    assert career_sites._avature_place(page + tail + more) == "Orlando, Florida, United States (+1 more)"


def test_avature_stops_when_the_site_repeats_a_page(monkeypatch):
    pages = []

    def get(url, params=None, **kw):
        if url.endswith("/Jobs"):
            pages.append(params["folderOffset"])
            return Resp("".join(f'<a href="/en_US/jobs/FolderDetail/R/{i}">x</a>' for i in range(5)))
        return Resp("<div>Location: Houston, TX</div>")
    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    monkeypatch.setattr(career_sites, "AVATURE_PER_TERM", 50)
    career_sites.fetch_avature({"provider": "avature", "company": "X", "base": "https://j.com",
                                "country": "US"}, ["a"])
    assert pages == [0, 20], "a short page does not end the term; a repeated one does"


def test_omterra_is_siemens_energy():
    from src.util import company_key, posting_key
    assert company_key("Siemens Energy") == company_key("Omterra") == company_key("Siemens Gamesa")
    assert company_key("Siemens") != company_key("Omterra")
    assert posting_key("https://jobs.siemens-energy.com/en_US/CareersMarketplace/FolderDetail/X/304678") == \
        posting_key("https://jobs.omterra.com/en_US/jobs/FolderDetail/X/304678")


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
