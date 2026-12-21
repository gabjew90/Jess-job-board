"""The budgeted Microsoft fetch and its pagination pilot (issue 399)."""
import json

import pytest
import requests

from src import health, screen, state
from src.sources import hyperscalers as h

CONFIG = {"title_exclusions": [], "title_keywords": ["power"], "description_keywords": [],
          "rescue_title_keywords": ["director"], "priority_topics": []}


class Resp:
    def __init__(self, status=200, data=None, headers=None):
        self.status_code, self._data, self.headers = status, data, headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self._data


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A Microsoft with 100 results a phrase; `site.refuse(kind, term, page)`
    decides what is refused. Records every request, in order."""
    class Site:
        calls, waits, seen, dropped = [], [], {}, {}
        refuse = staticmethod(lambda kind, term, page: None)
        title = "Power Manager"

        def run(self, terms=("a", "b", "c")):
            self.calls.clear()
            health._current.clear()
            return {j.url.split("/")[-1]: j for j in h.fetch_microsoft(list(terms), CONFIG)}

        def pilot(self):
            return json.loads(h.PILOT_FILE.read_text())

    s = Site()
    s.calls, s.waits, s.seen, s.dropped = [], [], {}, {}

    def get(url, params=None, **kw):
        if "pcsx" in url:
            call = ("search", params["query"], params["start"] // 10 + 1)
            data = {"data": {"count": 100, "positions": [
                {"id": f"{call[1]}{call[2]}{i}", "name": f"{s.title} {call[1]}{call[2]}{i}", "locations": ["US"]}
                for i in range(10)]}}
        else:
            call, data = ("describe", url.split("/")[-1], 0), {"job_description": "Own the power roadmap."}
        s.calls.append(call)
        return s.refuse(*call) or Resp(data=data)

    monkeypatch.setattr(h.requests, "get", get)
    monkeypatch.setattr(h.time, "sleep", s.waits.append)
    monkeypatch.setattr(h, "PILOT_FILE", tmp_path / "pilot.json")
    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(h, "microsoft_refusing", False)
    monkeypatch.setattr(state, "load", lambda: s.seen)
    monkeypatch.setattr(screen, "load", lambda: s.dropped)
    return s


def kinds(site):
    return [c[0] if c[0] == "describe" else c[2] for c in site.calls]


def test_first_pages_then_one_deeper_page_then_descriptions_within_budget(site):
    jobs = site.run()
    assert kinds(site)[:6] == [1, 1, 1, 2, 2, 2] and set(kinds(site)[6:]) == {"describe"}
    assert len(site.calls) == h.MICROSOFT_BUDGET and len(jobs) == 60
    assert sum(bool(j.description) for j in jobs.values()) == h.MICROSOFT_BUDGET - 6


def test_each_run_reads_another_depth_and_the_pilot_ends(site):
    depths = []
    for _ in range(h.PILOT_RUNS + 1):
        site.run()
        depths.append(sorted({c[2] for c in site.calls if c[0] == "search"}))
    assert depths == [[1, 2], [1, 3], [1, 4], [1, 5], [1, 2], [1]]
    run = site.pilot()["runs"][0]
    starts = [r["searches"][0]["term"] for r in site.pilot()["runs"]]
    assert starts == ["a", "b", "c", "a", "b"] and site.pilot()["turn"] == h.PILOT_RUNS + 1
    assert len(site.pilot()["runs"]) == h.PILOT_RUNS and run["requests"] == h.MICROSOFT_BUDGET
    assert run["searches"][0]["term"] == "a" and len(run["searches"][0]["ids"]) == 10


def test_only_roles_that_can_still_change_are_described(site, monkeypatch):
    """Scored, excluded and already read roles cost no request; one dropped
    unread comes last."""
    everything = site.run(["a"])
    described = {c[1] for c in site.calls if c[0] == "describe"}
    assert described and not described & {c[1] for c in (site.run(["a"]), site.calls)[1] if c[0] == "describe"}
    tracked, flagged, dropped, unscored, applied, excluded = list(everything.values())[:6]
    h.PILOT_FILE.unlink()
    rec = {"company": "Microsoft", "location": "US", "source": "microsoft"}
    site.seen[tracked.job_id] = {**rec, "title": tracked.title, "url": tracked.url, "score": 35}
    site.seen[flagged.job_id] = {**rec, "title": flagged.title, "url": flagged.url, "rescore": "why", "score": 35}
    site.seen[unscored.job_id] = {**rec, "title": unscored.title, "url": unscored.url}
    site.seen[applied.job_id] = {**rec, "title": applied.title, "url": applied.url, "rescore": "why",
                                 "score": 35, "applied": "2026-12-01"}
    site.dropped[dropped.job_id] = "2099-01-01"
    monkeypatch.setitem(CONFIG, "title_exclusions", [excluded.title.lower()])
    site.run(["a"])
    asked = [c[1] for c in site.calls if c[0] == "describe"]
    pid = lambda j: j.url.split("/")[-1]  # noqa: E731
    assert set(asked[:2]) == {pid(flagged), pid(unscored)} and asked[-1] == pid(dropped)
    assert not {pid(tracked), pid(applied), pid(excluded)} & set(asked)


def test_a_refusal_waits_as_asked_and_is_retried_once(site):
    refusals = [Resp(429, headers={"Retry-After": "7"})]
    site.refuse = lambda kind, term, page: refusals.pop() if term == "b" and refusals else None
    site.run()
    assert 7 in site.waits and [c[1] for c in site.calls[:4]] == ["a", "b", "b", "c"]
    assert not health._current["microsoft"]["failed"]


def test_repeated_refusals_end_the_run_and_keep_what_was_found(site):
    site.refuse = lambda kind, term, page: Resp(429) if term != "a" else None
    jobs = site.run(["a", "b", "c", "d", "e"])
    assert len(jobs) == 10 and [c[1] for c in site.calls] == ["a", "b", "b", "c", "c"]
    e = health._current["microsoft"]
    assert e["ok"] and (e["tried"], e["failed"]) == (5, 4) and site.pilot()["runs"][0]["stopped"]


def test_a_long_wait_is_not_sat_out(site):
    site.refuse = lambda kind, term, page: Resp(429, headers={"Retry-After": "3600"})
    assert site.run() == {} and len(site.calls) == 1 and max(site.waits) < 60


def test_refused_descriptions_cost_no_role(site):
    site.refuse = lambda kind, term, page: Resp(429) if kind == "describe" else None
    assert len(site.run()) == 60 and kinds(site).count("describe") == 4


def test_a_run_cut_short_does_not_use_up_a_depth(site):
    site.refuse = lambda kind, term, page: Resp(429) if page == 2 or term == "c" else None
    site.run()
    assert not site.pilot()["runs"][0]["counts"]
    site.refuse = lambda kind, term, page: None
    site.run()
    assert [r["depth"] for r in site.pilot()["runs"]] == [2, 2]


@pytest.mark.parametrize("answer", [Resp(data={}), Resp(404)])
def test_an_unreadable_description_is_tried_three_times(site, answer):
    site.refuse = lambda kind, term, page: answer if term == "a10" else None
    tries = 0
    for _ in range(5):
        site.run(["a"])
        tries += ("describe", "a10", 0) in site.calls
    assert tries == h.DESCRIPTION_TRIES and "a10" not in site.pilot()["described"]


def test_a_fault_at_microsoft_is_not_held_against_the_roles(site):
    site.refuse = lambda kind, term, page: Resp(data={}) if kind == "describe" else None
    site.run(["a"])
    assert site.pilot()["unread"] == {}


def test_the_pilot_gives_up_when_deeper_pages_never_answer(site):
    site.refuse = lambda kind, term, page: Resp(500) if page > 1 else None
    for _ in range(h.PILOT_TRIES + 2):
        site.run(["a"])
    assert len(site.pilot()["runs"]) == h.PILOT_TRIES and {c[2] for c in site.calls if c[0] == "search"} == {1}


def test_a_refusal_on_the_last_request_is_not_waited_out(site, monkeypatch):
    monkeypatch.setattr(h, "MICROSOFT_BUDGET", 1)
    site.refuse = lambda kind, term, page: Resp(429)
    assert site.run() == {} and len(site.calls) == 1 and max(site.waits) <= h.MICROSOFT_PAUSE


def test_a_refusal_never_reads_as_a_closed_role(monkeypatch):
    from src import expiry
    monkeypatch.setattr(h, "microsoft_refusing", False)
    answers = [Resp(data={"display_job_id": "7"}), Resp(429, data={"message": "slow down"})]
    asked = []
    monkeypatch.setattr(expiry.time, "sleep", lambda s: None)
    monkeypatch.setattr(expiry.requests, "get", lambda url, **kw: asked.append(url) or answers[len(asked) - 1])
    assert expiry._microsoft_alive("https://apply.careers.microsoft.com/careers/job/1") is None and len(asked) == 2
    monkeypatch.setattr(h, "microsoft_refusing", True)
    assert expiry._microsoft_alive("https://apply.careers.microsoft.com/careers/job/1") is None and len(asked) == 2


def test_microsoft_searches_its_own_terms_when_configured(monkeypatch):
    asked = []
    monkeypatch.setattr(h, "fetch_microsoft", lambda terms, config: asked.append(terms) or [])
    monkeypatch.setattr(h, "FETCHERS", {})
    h.fetch({"hyperscalers": {"microsoft": True}, "search_terms": ["a", "b"], "microsoft_terms": ["b"]})
    h.fetch({"hyperscalers": {"microsoft": True}, "search_terms": ["a", "b"]})
    assert asked == [["b"], ["a", "b"]]
