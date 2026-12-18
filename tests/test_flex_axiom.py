"""Model-free tests for the close watch on Flex and its Axiom spin-off
(owner, 2026-11-06): every posting under Workday facet sets, and EPC
Power's Paylocity board.

Run: python -m pytest -q tests
"""
import pytest

from src import expiry, state
from src.models import Job
from src.sources import career_sites, workday


class _Resp:
    def __init__(self, data=None, text=""):
        self._data, self.text, self.status_code = data, text, 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


BOARD = {"host": "x.wd1.myworkdayjobs.com", "tenant": "x", "site": "Careers", "company": "Flex",
         "facet_sets": [{"company": "Flex (Axiom)", "facets": {"Co": ["axm"]}},
                        {"facets": {"Country": ["us"]}}]}


def test_facet_sets_page_every_posting_and_the_first_set_names_the_company(monkeypatch):
    postings = {"axm": [f"/job/A_{i}" for i in range(3)],
                "us": ["/job/A_0"] + [f"/job/U_{i}" for i in range(44)]}
    calls = []

    def post(url, json, **kw):
        key = next(iter(json["appliedFacets"].values()))[0]
        calls.append((key, json["offset"]))
        rows = postings[key][json["offset"]:json["offset"] + json["limit"]]
        total = len(postings[key]) if json["offset"] == 0 else 0  # Workday: first page only
        return _Resp({"total": total, "jobPostings": [
            {"title": p, "externalPath": p, "locationsText": "USA, TX, Austin"} for p in rows]})

    monkeypatch.setattr(workday.requests, "post", post)
    monkeypatch.setattr(workday.time, "sleep", lambda s: None)
    jobs = workday.fetch_board(BOARD, ["ignored"])
    assert len(jobs) == 47, "3 Axiom + 44 more US, the shared one once"
    assert {j.company for j in jobs if "A_" in j.title} == {"Flex (Axiom)"}
    assert [o for k, o in calls if k == "us"] == [0, 20, 40]


PAGE = """<script>window.pageData = {"Jobs":[
 {"JobId":1,"JobTitle":"Product Manager","PublishedDate":"2026-05-05T10:00:00-06:00",
  "Description":"Owns the PCS roadmap. $150,000 - $180,000 per year","IsInternal":false,
  "JobLocation":{"City":"Poway","State":"CA"},"IsRemote":false},
 {"JobId":2,"JobTitle":"Senior Director of Sales","PublishedDate":"2026-11-02T10:00:00-06:00",
  "Description":"","IsInternal":false,"JobLocation":{"City":null,"State":null},"IsRemote":true},
 {"JobId":3,"JobTitle":"Internal only","IsInternal":true,"JobLocation":{}},
 {"JobId":4,"JobTitle":null,"IsInternal":false,"JobLocation":{}}
]};</script>"""


def test_paylocity_reads_the_board_pages_json(monkeypatch):
    monkeypatch.setattr(career_sites.requests, "get", lambda url, **kw: _Resp(text=PAGE))
    jobs = career_sites.fetch_paylocity({"company": "EPC Power", "guid": "g"}, [])
    assert [(j.title, j.location, j.work_mode, j.date_posted) for j in jobs] == [
        ("Product Manager", "Poway, CA", "", "2026-05-05"),
        ("Senior Director of Sales", "Remote", "remote", "2026-11-02")]
    assert jobs[0].url.endswith("/Recruiting/Jobs/Details/1") and jobs[0].pay
    assert "paylocity" in expiry.ATS_PROVIDERS, "a full list: closures by snapshot"



def test_a_unit_posting_matches_the_one_stored_as_flex():
    url = "https://flextronics.wd1.myworkdayjobs.com/en-US/Careers/job/Dallas/EE-Manager_WD214999-1"
    seen: dict = {}
    state.split_new([Job("Electrical Engineering Manager", "Flex", "USA, TX, Dallas", url, "workday")], seen)
    unit = Job("Electrical Engineering Manager", "Flex (Crown Technical Systems)",
               "USA, TX, Dallas", url, "workday")
    assert state.split_new([unit], seen) == [] and len(seen) == 1


def test_a_stale_facet_skips_its_set_but_not_the_board(monkeypatch):
    def post(url, json, **kw):
        if "Co" in json["appliedFacets"]:
            raise RuntimeError("400 Bad Request")
        return _Resp({"total": 1, "jobPostings": [
            {"title": "PM", "externalPath": "/job/U_1", "locationsText": "USA"}]})
    monkeypatch.setattr(workday.requests, "post", post)
    assert [j.title for j in workday.fetch_board(BOARD, [])] == ["PM"]
    monkeypatch.setattr(workday.requests, "post", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(RuntimeError):
        workday.fetch_board(BOARD, [])


def test_paylocity_without_a_jobs_list_fails_rather_than_closing_everything(monkeypatch):
    page = "<script>window.pageData = {\"Departments\":[]};</script>"
    monkeypatch.setattr(career_sites.requests, "get", lambda url, **kw: _Resp(text=page))
    with pytest.raises(ValueError):
        career_sites.fetch_paylocity({"company": "EPC Power", "guid": "g"}, [])


class _R:
    headers = {}

    def __init__(self, code, postings=()):
        self.status_code, self._p = code, list(postings)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} error")

    def json(self):
        return {"jobPostings": [{"title": t, "externalPath": f"/job/{t}", "locationsText": "US"}
                                for t in self._p]}


@pytest.fixture
def quiet(monkeypatch):
    waits = []
    monkeypatch.setattr(workday.time, "sleep", waits.append)
    monkeypatch.setattr(workday, "_slept", 0.0)
    monkeypatch.setattr(workday, "_gave_up", set())
    return waits


def test_workday_429_waits_retries_and_then_stops_waiting_on_that_host(monkeypatch, quiet):
    answers = [429, 429, 200]
    monkeypatch.setattr(workday.requests, "get", lambda url, **kw: _R(answers.pop(0) if answers else 429))
    assert workday.request("GET", "https://x.wd1.myworkdayjobs.com/a").status_code == 200
    assert quiet == [8, 20]
    assert workday.request("GET", "https://x.wd1.myworkdayjobs.com/a").status_code == 429
    quiet.clear()
    assert workday.request("GET", "https://x.wd1.myworkdayjobs.com/a").status_code == 429
    assert quiet == [], "a host that exhausted its retries gets single attempts"


def test_workday_waits_stop_once_the_run_budget_is_spent(monkeypatch, quiet):
    monkeypatch.setattr(workday.requests, "get", lambda url, **kw: _R(429))
    monkeypatch.setattr(workday, "_slept", workday.WAIT_BUDGET - 5)
    workday.request("GET", "https://y.wd1.myworkdayjobs.com/a")
    assert quiet == []


def _boards(*names):
    return {"search_terms": ["t1", "t2", "t3"],
            "workday_boards": [{"host": f"{n}.wd1.myworkdayjobs.com", "tenant": n, "site": "S",
                                "company": n} for n in names]}


def test_fetch_interleaves_boards_and_requeues_a_refused_search(monkeypatch, quiet):
    from src import health
    calls, refused = [], {("a", "t2"): 1}

    def post(url, json, **kw):
        tenant, term = url.split("/")[2].split(".")[0], json["searchText"]
        calls.append((tenant, term))
        if refused.get((tenant, term)):
            refused[(tenant, term)] -= 1
            return _R(429)
        return _R(200, [f"{tenant}-{term}"])

    monkeypatch.setattr(workday.requests, "post", post)
    monkeypatch.setattr(health, "_current", {})
    jobs = workday.fetch(_boards("a", "b"))
    assert calls[:4] == [("a", "t1"), ("b", "t1"), ("a", "t2"), ("b", "t2")], "one request per board per pass"
    assert calls[-1] == ("a", "t2") and len(jobs) == 6, "the refused search ran again at the end"
    assert all(v["ok"] for v in health._current.values())


def test_fetch_reports_a_mostly_refused_board_and_stops_when_blocked(monkeypatch, quiet):
    from src import health
    calls = []

    def post(url, json, **kw):
        tenant = url.split("/")[2].split(".")[0]
        calls.append(tenant)
        if tenant == "down":
            raise RuntimeError("404 Not Found")
        return _R(200, [json["searchText"]]) if (tenant, json["searchText"]) == ("part", "t1") else _R(429)

    monkeypatch.setattr(workday.requests, "post", post)
    monkeypatch.setattr(health, "_current", {})
    workday.fetch(_boards("part", "down"))
    assert calls.count("down") == 1, "a board that fails outright is not searched again"
    assert calls.count("part") == 1 + 2 * workday.MAX_TRIES, "each refused search: three tries, then done"
    assert not health._current["workday:part"]["ok"], "one of three searches is an outage"
    assert not health._current["workday:down"]["ok"]
    calls.clear()
    monkeypatch.setattr(workday.requests, "post", lambda url, json, **kw: calls.append(1) or _R(429))
    workday.fetch(_boards(*[f"b{i}" for i in range(10)]))
    assert len(calls) <= 30 + workday.BLOCKED_AFTER, "a blocked address is not hammered with retries"


def test_two_sites_of_one_tenant_report_health_separately(monkeypatch, quiet):
    from src import health

    def post(url, json, **kw):
        if "/Second/" in url:
            raise RuntimeError("503 Service Unavailable")
        return _Resp({"total": 1, "jobPostings": [
            {"title": "Product Manager", "externalPath": "/job/P_1", "locationsText": "USA, Remote"}]})

    monkeypatch.setattr(workday.requests, "post", post)
    monkeypatch.setattr(workday.time, "sleep", lambda s: None)
    monkeypatch.setattr(health, "_current", {})
    sets = [{"facets": {"Country": ["us"]}}]
    boards = [{"host": "x.wd1.myworkdayjobs.com", "tenant": "x", "site": "Careers",
               "company": "Flex", "facet_sets": sets},
              {"host": "x.wd1.myworkdayjobs.com", "tenant": "x", "site": "Second", "label": "x-second",
               "company": "Flex (Axiom)", "facet_sets": sets}]
    jobs = workday.fetch_direct({"search_terms": ["t1"], "workday_boards": boards})
    assert [j.url for j in jobs] == ["https://x.wd1.myworkdayjobs.com/en-US/Careers/job/P_1"]
    assert health._current["workday:x"]["ok"] and not health._current["workday:x-second"]["ok"]
    assert workday.board_label(boards[0]) == "workday:x"


def test_a_workday_posting_on_another_site_of_the_tenant_reopens_a_closed_record_once(monkeypatch):
    from src import state
    from src.models import Job
    old = "https://x.wd1.myworkdayjobs.com/en-US/Careers/job/USA-Remote/Engineering-Product-Manager_WD223680-2"
    new = "https://x.wd1.myworkdayjobs.com/en-US/AXIOM_Careers/job/USA-Remote/Engineering-Product-Manager_WD223680-2"
    job = Job(title="Engineering Product Manager", company="Flex (Axiom)", location="USA, Remote",
              url=new, source="workday")
    rec = {"active": False, "closed": "2026-11-04", "source": "workday", "url": old}
    assert state._reopen(rec, job) is True and rec["active"] is True
    rec.update(active=False, closed="2026-11-20")
    assert state._reopen(rec, job) is False, "it cannot flap"
    # The same site listing it again reopens it once too (41 such records on
    # 2026-12-17), unless the Workday cache found that page gone.
    same_site = {"active": False, "closed": "2026-11-04", "source": "workday", "url": new}
    gone = {"active": False, "closed": "2026-11-04", "source": "workday", "url": new}
    assert state._reopen(same_site, job) is True
    same_site.update(active=False, closed="2026-11-20")
    assert state._reopen(same_site, job) is False, "it cannot flap"
    monkeypatch.setattr(workday, "cached_alive", lambda url: False)
    assert state._reopen(gone, job) is False, "not on a page the cache found gone"
    indeed = {"active": False, "closed": "2026-11-04", "source": "indeed",
              "url": "https://www.indeed.com/viewjob?jk=c987456fab385e7a"}
    assert state._reopen(indeed, job) is False


def test_workday_health_labels_are_unique_in_config():
    import json
    from pathlib import Path

    from src.sources import workday
    boards = json.loads((Path(__file__).parent.parent / "config.json").read_text(encoding="utf-8"))["workday_boards"]
    labels = [workday.board_label(b) for b in boards]
    assert len(labels) == len(set(labels)), "a tenant's second site needs its own \"label\""
