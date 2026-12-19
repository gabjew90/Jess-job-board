"""Oracle Recruiting Cloud career sites (Vertiv, Oracle), without the network.

Run: python -m pytest -q tests
"""
from src import expiry, health
from src.sources import career_sites

HOST = "https://egup.fa.us2.oraclecloud.com"


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(response=self)


def test_oracle_search_keeps_us_postings_with_descriptions(monkeypatch):
    urls = []

    def get(url, **kw):
        urls.append(url)
        if "recruitingCEJobRequisitions?" in url:
            return Resp({"items": [{"TotalJobsCount": 900, "requisitionList": [
                {"Id": "20260518", "Title": "Sr. Product Manager, Data Center Infrastructure",
                 "PrimaryLocation": "Austin, TX, United States", "PrimaryLocationCountry": "US",
                 "PostedDate": "2026-12-10", "WorkplaceType": "On-Site"},
                {"Id": "1", "Title": "Product Manager", "PrimaryLocation": "Pune, India",
                 "PrimaryLocationCountry": "IN", "PostedDate": "2026-12-01"}]}]})
        return Resp({"items": [{"ExternalDescriptionStr": "<p>Own UPS products. $180,000 - $230,000</p>"}]})

    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    monkeypatch.setattr(health, "_current", {})
    entry = {"provider": "oracle", "company": "Vertiv", "host": HOST, "site": "CX_1", "country": "US"}
    jobs = career_sites.fetch_oracle(entry, ["product manager"])
    assert [j.title for j in jobs] == ["Sr. Product Manager, Data Center Infrastructure"]
    job = jobs[0]
    assert job.url == HOST + "/hcmUI/CandidateExperience/en/sites/CX_1/job/20260518"
    assert job.work_mode == "onsite" and job.date_posted == "2026-12-10"
    assert "Own UPS products" in job.description and job.pay
    # The finder's separators go literally; only the keyword is quoted.
    assert "finder=findReqs;siteNumber=CX_1,keyword=product%20manager,limit=25" in urls[0]
    assert health._current["oracle:Vertiv"]["cut"] == 1


def test_oracle_reads_on_past_a_page_of_other_countries(monkeypatch):
    def page(offset):
        if offset == 0:   # a full page, none in the US
            return [{"Id": str(i), "Title": "PM", "PrimaryLocation": "Pune",
                     "PrimaryLocationCountry": "IN"} for i in range(25)]
        return [{"Id": "99", "Title": "Product Manager (Remote)", "WorkplaceType": "On-Site",
                 "PrimaryLocation": "Pune", "PrimaryLocationCountry": "IN",
                 "secondaryLocations": [{"Name": "Columbus, OH, United States", "CountryCode": "US"}]}]

    def get(url, **kw):
        if "recruitingCEJobRequisitions?" in url:
            offset = int(url.split("offset=")[1].split(",")[0])
            return Resp({"items": [{"TotalJobsCount": 26, "requisitionList": page(offset)}]})
        return Resp({"items": [{}]})

    monkeypatch.setattr(career_sites.requests, "get", get)
    monkeypatch.setattr(career_sites.time, "sleep", lambda s: None)
    monkeypatch.setattr(health, "_current", {})
    entry = {"provider": "oracle", "company": "Vertiv", "host": HOST, "site": "CX_1", "country": "US"}
    [job] = career_sites.fetch_oracle(entry, ["product manager"])
    # The US place is shown first, and the title's "(Remote)" wins.
    assert job.location.startswith("Columbus, OH") and job.work_mode == "remote"


def test_oracle_probe_reads_an_empty_answer_as_gone(monkeypatch):
    answers = {"20260518": {"items": [{"Id": "20260518"}]}, "2": {"items": []}, "3": {"title": "error"}}
    monkeypatch.setattr(expiry.requests, "get",
                        lambda url, **kw: Resp(answers[url.split("Id=%22")[1].split("%22")[0]]))
    url = HOST + "/hcmUI/CandidateExperience/en/sites/CX_1/job/{}"
    assert expiry.PROBES["oracle"]({"url": url.format("20260518")}) is True
    assert expiry.PROBES["oracle"]({"url": url.format("2")}) is False
    assert expiry.PROBES["oracle"]({"url": url.format("3")}) is None   # unexpected shape
    assert expiry.PROBES["oracle"]({"url": "https://example.com/x"}) is None
