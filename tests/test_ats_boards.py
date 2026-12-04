"""Model-free tests for the ATS board fetchers.

Run: python -m pytest -q tests
"""
import pytest

from src import health
from src.sources import ats_boards


class Resp:
    def __init__(self, body=None, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(ats_boards.time, "sleep", lambda s: None)


GH_JOB = {"id": 42, "title": "Director, Substation & Grid Engineering",
          "location": {"name": "Houston, TX"}, "updated_at": "2026-11-20T10:00:00Z",
          "content": "&lt;p&gt;Lead grid interconnection.&lt;/p&gt;",
          "absolute_url": "https://nscale.com/careers?gh_jid=42"}


@pytest.mark.parametrize("region,board_host", [
    ("", "job-boards.greenhouse.io"),
    ("eu", "job-boards.eu.greenhouse.io"),
])
def test_greenhouse_reads_one_api_and_links_to_the_region_host(monkeypatch, region, board_host):
    # One API for every region (boards-api.eu.greenhouse.io does not exist).
    api = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    calls = []

    def get(url, **kw):
        calls.append(url)
        return Resp({"jobs": [GH_JOB]})
    monkeypatch.setattr(ats_boards.requests, "get", get)
    jobs = ats_boards.fetch_greenhouse("acme", "Acme", region=region)
    assert calls == [api]
    (job,) = jobs
    assert job.source == "greenhouse" and job.title.startswith("Director")
    # An embedded-board absolute_url is replaced by the board's own deep link.
    assert job.url == f"https://{board_host}/acme/jobs/42"


def test_greenhouse_keeps_a_direct_posting_link(monkeypatch):
    # What the live EU board returns: the posting's own link on the EU host.
    link = "https://job-boards.eu.greenhouse.io/acme/jobs/42"
    monkeypatch.setattr(ats_boards.requests, "get",
                        lambda url, **kw: Resp({"jobs": [{**GH_JOB, "absolute_url": link}]}))
    (job,) = ats_boards.fetch_greenhouse("acme", "Acme", region="eu")
    assert job.url == link


def test_fetch_passes_region_only_when_set(monkeypatch):
    seen = []
    monkeypatch.setattr(ats_boards, "PROVIDERS", {
        **ats_boards.PROVIDERS,
        "greenhouse": lambda b, c, region="": seen.append((b, region)) or [],
        "ashby": lambda b, c: seen.append((b, None)) or [],
    })
    monkeypatch.setattr(health, "record", lambda *a, **k: None)
    ats_boards.fetch({"ats_boards": [
        {"provider": "greenhouse", "board": "nscale", "region": "eu", "company": "Nscale"},
        {"provider": "greenhouse", "board": "armada", "company": "Armada"},
        {"provider": "ashby", "board": "mavria", "company": "Mavria"},
    ]})
    assert seen == [("nscale", "eu"), ("armada", ""), ("mavria", None)]


@pytest.mark.parametrize("entry", [
    {"provider": "ashby", "board": "x", "region": "eu", "company": "X"},
    {"provider": "greenhouse", "board": "x", "region": "apac", "company": "X"},
])
def test_a_bad_region_skips_the_board_without_marking_the_provider_unhealthy(monkeypatch, entry):
    recorded, fetched = {}, []
    monkeypatch.setattr(ats_boards, "PROVIDERS", {
        **ats_boards.PROVIDERS,
        "ashby": lambda b, c: fetched.append(b) or [],
        "greenhouse": lambda b, c, region="": fetched.append(b) or [],
    })
    monkeypatch.setattr(health, "record",
                        lambda key, ok, **k: recorded.__setitem__(key, ok))
    ats_boards.fetch({"ats_boards": [entry, {**entry, "board": "y", "region": ""}]})
    assert fetched == ["y"]
    assert recorded == {f"{entry['provider']}:y": True}


def test_region_is_case_insensitive(monkeypatch):
    seen = []
    monkeypatch.setattr(ats_boards, "PROVIDERS", {
        **ats_boards.PROVIDERS,
        "greenhouse": lambda b, c, region="": seen.append(region) or [],
    })
    monkeypatch.setattr(health, "record", lambda *a, **k: None)
    ats_boards.fetch({"ats_boards": [
        {"provider": "greenhouse", "board": "n", "region": "EU", "company": "N"}]})
    assert seen == ["eu"]


RIPPLING_LIST = [
    {"uuid": "u1", "name": "Technical Project Manager II",
     "department": {"id": "d", "label": "Technology"},
     "url": "https://ats.rippling.com/torus/jobs/u1",
     "workLocation": {"label": "Salt Lake City, UT", "id": "l"}},
    {"uuid": "u2", "name": "Field Superintendent",
     "department": {"id": "d", "label": "Field Operations"},
     "url": "https://ats.rippling.com/torus/jobs/u2",
     "workLocation": {"label": "Salt Lake City, UT", "id": "l"}},
]


def test_rippling_reads_list_and_details(monkeypatch):
    api = "https://api.rippling.com/platform/api/ats/v1/board/torus/jobs"

    def get(url, **kw):
        if url == api:
            return Resp(RIPPLING_LIST)
        if url == f"{api}/u1":
            return Resp({"description": {"company": "<p>About Torus</p>",
                                         "role": "<p>Run <b>BESS</b> builds. $120,000 - $150,000 a year</p>"},
                         "createdOn": "2026-08-12T08:57:53.067000-07:00"})
        return Resp(None, status=500)   # u2's detail fails
    monkeypatch.setattr(ats_boards.requests, "get", get)
    jobs = ats_boards.fetch_rippling("torus", "Torus")
    assert [j.title for j in jobs] == ["Technical Project Manager II", "Field Superintendent"]
    first, second = jobs
    assert (first.source, first.company, first.location) == ("rippling", "Torus", "Salt Lake City, UT")
    assert first.url == "https://ats.rippling.com/torus/jobs/u1"
    assert first.date_posted == "2026-08-12"
    assert "BESS builds" in first.description and "About Torus" not in first.description
    assert first.pay
    # A failed detail keeps the posting: the list decides what is open.
    assert second.description == "" and second.date_posted == ""


def test_rippling_refuses_a_non_list_answer(monkeypatch):
    monkeypatch.setattr(ats_boards.requests, "get", lambda url, **kw: Resp({"error": "x"}))
    with pytest.raises(ValueError):
        ats_boards.fetch_rippling("torus", "Torus")


def test_rippling_is_a_full_list_source():
    from src import expiry
    assert "rippling" in expiry.ATS_PROVIDERS


def test_rippling_fails_the_board_when_details_keep_failing(monkeypatch):
    api = "https://api.rippling.com/platform/api/ats/v1/board/torus/jobs"
    rows = [dict(RIPPLING_LIST[0], uuid=f"u{i}") for i in range(10)]
    calls = []

    def get(url, **kw):
        calls.append(url)
        return Resp(rows) if url == api else Resp(None, status=429)
    monkeypatch.setattr(ats_boards.requests, "get", get)
    with pytest.raises(RuntimeError):
        ats_boards.fetch_rippling("torus", "Torus")
    assert len(calls) == 1 + ats_boards.RIPPLING_MAX_STREAK   # stops early
