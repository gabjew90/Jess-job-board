"""Model-free tests for the expiry sweep: snapshot diff for full-list
sources, per-source liveness probes for the rest, and no timer anywhere.

Run: python -m pytest -q tests
"""
import pytest

from src import expiry, health
from src.models import Job


def rec(source, url="https://x/1", **kw):
    base = {"active": True, "source": source, "url": url, "title": "Director, Power",
            "company": "Acme", "location": "US", "first_seen": "2020-01-01",
            "date_posted": "2020-01-01"}
    base.update(kw)
    return base


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(expiry.time, "sleep", lambda s: None)
    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(expiry, "CONFIRM_HOURS", 0)   # one look closes, but where a test says otherwise
    monkeypatch.setattr(expiry, "PROBES", dict(expiry.PROBES))
    monkeypatch.setattr(expiry, "_indeed_expired", lambda keys: {})


def test_no_timer_old_unprobed_posting_stays_open():
    seen = {"a": rec("meta", first_seen="2019-01-01", date_posted="2019-01-01")}
    closed = expiry.sweep(seen, [], {})
    assert closed == [] and seen["a"]["active"] is True


def test_full_list_provider_diff_closes_only_when_healthy():
    health.record("edged:all", ok=True, count=5)
    seen = {"gone": rec("edged"), "kept": rec("edged", title="Kept role")}
    present = [Job(title="Kept role", company="Acme", location="US",
                   url="https://x/k", source="edged")]
    seen["kept"]["url"] = present[0].url
    expiry.sweep({"kept": seen["kept"], present[0].job_id: seen["kept"]} | {"gone": seen["gone"]}, present, {})
    assert seen["gone"]["active"] is False and seen["kept"]["active"] is True

    health._current.clear()
    health.record("edged:all", ok=False, error="boom")
    again = {"gone2": rec("edged")}
    expiry.sweep(again, [], {})
    assert again["gone2"]["active"] is True  # outage: nothing expires


def test_probe_closes_only_on_definitive_no(monkeypatch):
    verdicts = {"dead": False, "alive": True, "unknown": None}
    monkeypatch.setitem(expiry.PROBES, "workday", lambda r: verdicts[r["url"]])
    seen = {k: rec("workday", url=k) for k in verdicts}
    closed = expiry.sweep(seen, [], {})
    assert [r["url"] for r in closed] == ["dead"]
    assert seen["alive"]["active"] and seen["unknown"]["active"]
    assert seen["dead"]["active"] is False and seen["dead"]["closed"]


def test_indeed_batch_expired_or_forgotten_closes(monkeypatch):
    monkeypatch.setattr(expiry, "_indeed_expired",
                        lambda keys: {"aaaaaaaaaaaaaaaa": False, "bbbbbbbbbbbbbbbb": True})
    seen = {"open": rec("indeed", url="https://www.indeed.com/viewjob?jk=aaaaaaaaaaaaaaaa"),
            "expired": rec("indeed", url="https://www.indeed.com/viewjob?jk=bbbbbbbbbbbbbbbb"),
            "forgotten": rec("indeed", url="https://www.indeed.com/viewjob?jk=cccccccccccccccc")}
    expiry.sweep(seen, [], {})
    assert seen["open"]["active"] is True
    assert seen["expired"]["active"] is False and seen["forgotten"]["active"] is False


def test_indeed_api_unavailable_closes_nothing(monkeypatch):
    monkeypatch.setattr(expiry, "_indeed_expired", lambda keys: None)
    seen = {"a": rec("indeed", url="https://www.indeed.com/viewjob?jk=aaaaaaaaaaaaaaaa")}
    assert expiry.sweep(seen, [], {}) == [] and seen["a"]["active"] is True


def test_suspect_probe_closes_nothing(monkeypatch):
    monkeypatch.setitem(expiry.PROBES, "successfactors", lambda r: False)
    seen = {str(i): rec("successfactors", url=f"https://x/{i}") for i in range(30)}
    assert expiry.sweep(seen, [], {}) == []
    assert all(r["active"] for r in seen.values())

    # Below the threshold the same verdicts do close.
    few = {str(i): rec("successfactors", url=f"https://x/{i}") for i in range(5)}
    assert len(expiry.sweep(few, [], {})) == 5


def test_probe_url_parsers():
    assert expiry.WORKDAY_URL.match(
        "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/Israel-Tel-Aviv/Senior-Data-Center-Engineer_JR2023708"
    ).groups() == ("nvidia", "wd5", "NVIDIAExternalCareerSite", "Israel-Tel-Aviv/Senior-Data-Center-Engineer_JR2023708")
    assert expiry.INDEED_KEY.search("https://www.indeed.com/viewjob?jk=d4bebf725b1a1a74").group(1) == "d4bebf725b1a1a74"
    assert expiry._workday_alive("https://example.com/not-workday") is None
    assert expiry._smartrecruiters_alive("https://example.com/x") is None
    assert expiry._jibe_alive("https://example.com/x") is None


# --- SuccessFactors: removed postings that still answer 200 -------------

class _SFResp:
    def __init__(self, text, url, status=200):
        self.text, self.url, self.status_code = text, url, status


SF_URL = "https://careers.pge.com/job/Oakland-Principal-Electric-Program-Manager-CA-94612/1434989200/"
SF_TITLE = "Principal Electric Program Manager"
SF_SHELL = (f"<html><head><title>{SF_TITLE} Job Details | "
            "Pacific Gas And Electric Company</title></head><body>"
            "<nav>Search All Jobs</nav></body></html>")
# PG&E's live pages carry the title field; NextEra's carry only the posting block.
SF_LIVE_PGE = SF_SHELL.replace("<nav>", '<span data-careersite-propertyid="title">x</span><nav>')
SF_LIVE_NEXTERA = SF_SHELL.replace(
    "<nav>", '<div itemprop="description">Requisition ID # 1. Lead gas development.</div><nav>')


def _search_page(*ids):
    return "".join(f'<a class="jobTitle-link" href="/job/Oakland-Role/{i}/">Role</a>' for i in ids)


def _fake_site(page, results):
    """requests.get stand-in: the posting URL serves `page`; the search
    serves `results`, a list of pages (lists of requisition ids) in request
    order (the last repeating, as the real search does), or an int status
    for a failing search."""
    calls = []

    def get(url, params=None, **kw):
        if "/search/" not in url:
            text, status = page if isinstance(page, tuple) else (page, 200)
            return _SFResp(text, url if "errorpage" not in text else url + "errorpage/", status)
        if isinstance(results, int):
            return _SFResp("", url, results)
        n = len(calls)
        calls.append(params["startrow"])
        return _SFResp(_search_page(*(results[n] if n < len(results) else results[-1])), url)
    return get


@pytest.mark.parametrize("page,results,want", [
    (SF_LIVE_PGE, [], True),
    (SF_LIVE_NEXTERA, [], True),                     # no title field: the block decides
    (SF_SHELL, [["1400000001"], ["1400000002"]], False),             # shell, gone from search (2026-10-02)
    (SF_SHELL, [["1400000001"], ["1434989200"]], True),         # shell, but listed on page 2: a bad load
    (SF_SHELL, 503, None),                             # search unreadable
    (SF_SHELL, [[]], None),                            # search returned no job links at all
    (("<title>x</title>", 503), [], None),
    ("<title>Access denied</title>", [], None),        # not the site's job shell
])
def test_successfactors_probe(monkeypatch, page, results, want):
    monkeypatch.setattr(expiry.requests, "get", _fake_site(page, results))
    assert expiry._successfactors_alive(SF_URL, SF_TITLE) is want


def test_successfactors_error_redirect(monkeypatch):
    monkeypatch.setattr(expiry.requests, "get", lambda url, **k: _SFResp("", url + "errorpage/"))
    assert expiry._successfactors_alive(SF_URL, SF_TITLE) is False


def test_search_that_never_ends_is_unknown(monkeypatch):
    pages = [[str(1400000000 + n)] for n in range(100)]               # always a fresh page
    monkeypatch.setattr(expiry.requests, "get", _fake_site(SF_SHELL, pages))
    assert expiry._successfactors_alive(SF_URL, SF_TITLE) is None


# --- Indeed copies whose employer page is gone ---------------------------

NRG_LINK = ("https://career4.successfactors.com/career?company=C0004920031P"
            "&career_ns=job_listing&career_job_req_id=45819&lang=en_US&source=Indeed")
NRG_GONE = ("<td>This job cannot be viewed at this time. It has either been "
            "deleted or is no longer available for application.</td>")


def indeed(n, apply_url, own=True):
    return rec("indeed", url=f"https://www.indeed.com/viewjob?jk={n:016x}",
               apply_url=apply_url, apply_url_own=own)


@pytest.fixture
def indeed_live(monkeypatch):
    monkeypatch.setattr(expiry, "_indeed_expired", lambda keys: {k: False for k in keys})


def test_indeed_copy_closes_when_its_employer_page_is_gone(monkeypatch, indeed_live):
    """NRG, 2026-10-02: Indeed still listed the role; NRG's link said gone."""
    monkeypatch.setattr(expiry.requests, "get", lambda url, **k: _SFResp(NRG_GONE, url))
    seen = {"nrg": indeed(1, NRG_LINK),
            "other": indeed(2, "https://example.com/careers/1"),
            "borrowed": indeed(3, NRG_LINK, own=False)}   # link from a twin elsewhere
    closed = expiry.sweep(seen, [], {})
    assert closed == [seen["nrg"]]
    assert seen["other"]["active"] and seen["borrowed"]["active"]


def test_portal_notice_must_repeat(monkeypatch):
    pages = iter([_SFResp(NRG_GONE, NRG_LINK), _SFResp("<title>Job</title>", NRG_LINK)])
    monkeypatch.setattr(expiry.requests, "get", lambda url, **k: next(pages))
    assert expiry._sf_legacy_alive(NRG_LINK) is True


def test_a_broken_employer_probe_closes_nothing(monkeypatch, indeed_live):
    """Workday answering 404 for every link reads as a broken probe."""
    monkeypatch.setattr(expiry, "PROBES", {**expiry.PROBES, "workday": lambda r: False})
    seen = {f"w{n}": indeed(n, f"https://aes.wd1.myworkdayjobs.com/AES_US/job/X/R{n}")
            for n in range(6)}
    assert expiry.sweep(seen, [], {}) == []


def test_employer_links_are_read_when_the_indeed_api_is_down(monkeypatch):
    monkeypatch.setattr(expiry, "_indeed_expired", lambda keys: None)
    monkeypatch.setattr(expiry.requests, "get", lambda url, **k: _SFResp(NRG_GONE, url))
    seen = {"nrg": indeed(1, NRG_LINK)}
    assert expiry.sweep(seen, [], {}) == [seen["nrg"]]


@pytest.mark.parametrize("url", [
    "https://aes.wd1.myworkdayjobs.com/AES_US/job/US-UT/Engineer_R1?source=Indeed",
    "https://aes.wd1.myworkdayjobs.com/AES_US/job/US-UT/Engineer_R1/apply",
    "https://aes.wd1.myworkdayjobs.com/AES_US/job/US-UT/Engineer_R1/apply/applyManually?src=x",
    "https://aes.wd1.myworkdayjobs.com/AES_US/job/US-UT/Engineer_R1/",
])
def test_workday_apply_links_point_at_the_posting(url):
    assert expiry._apply_target({"apply_url": url, "apply_url_own": True}) == (
        "workday", "https://aes.wd1.myworkdayjobs.com/AES_US/job/US-UT/Engineer_R1")


def test_unreadable_or_unprobed_links_are_not_targets():
    assert expiry._apply_target({"apply_url": "https://careers.google.com/jobs/results/1-x/",
                                 "apply_url_own": True}) is None
    assert expiry._apply_target({"apply_url": "", "apply_url_own": True}) is None
    assert expiry._apply_target({"apply_url": NRG_LINK}) is None   # not known to be its own


def test_own_apply_link_is_marked_and_refreshed():
    from src import state
    job = Job("Director", "NRG Energy", "Houston, TX", "https://www.indeed.com/viewjob?jk=1",
              "indeed", apply_url=NRG_LINK)
    seen: dict = {}
    state.split_new([job], seen)
    assert seen[job.job_id]["apply_url_own"] is True
    seen[job.job_id].update(apply_url="https://old.example/1", apply_url_own=False)
    state.split_new([job], seen)                      # the posting's link moved
    assert seen[job.job_id]["apply_url"] == NRG_LINK
    assert seen[job.job_id]["apply_url_own"] is True


# --- Workday: removed postings that answer 403 S22 ----------------------

class _WDResp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


WD_URL = ("https://flextronics.wd1.myworkdayjobs.com/en-US/Careers/job/USA-Remote/"
          "Product-Line-Director--DC-Power-and-BESS_WD229281-1")


def _wd(monkeypatch, get_status, listed_paths, total=None, search_status=200):
    searched = []
    monkeypatch.setattr(expiry.requests, "get",
                        lambda url, **kw: _WDResp(get_status, {"errorCode": "S22"}))

    def post(url, json=None, **kw):
        searched.append(json["searchText"])
        return _WDResp(search_status, {"total": len(listed_paths) if total is None else total,
                                       "jobPostings": [{"externalPath": p} for p in listed_paths]})
    monkeypatch.setattr(expiry.requests, "post", post)
    return searched


def test_workday_403_s22_closes_when_search_lacks_the_requisition(monkeypatch):
    searched = _wd(monkeypatch, 403, ["/job/USA-Remote/Other_WD230494-1"])
    assert expiry._workday_alive(WD_URL) is False
    assert searched == ["WD229281"]


def test_workday_403_s22_stays_open_when_search_lists_it(monkeypatch):
    _wd(monkeypatch, 403, ["/job/USA-Remote/Product-Line-Director--DC-Power-and-BESS_WD229281-1"])
    assert expiry._workday_alive(WD_URL) is True


def test_workday_403_s22_prefix_hit_is_not_a_match(monkeypatch):
    _wd(monkeypatch, 403, ["/job/USA-Remote/Other_WD2292810", "/job/USA-Remote/Other_WD2292812-1"])
    assert expiry._workday_alive(WD_URL) is False


def test_workday_403_s22_unsure_search_is_unknown(monkeypatch):
    _wd(monkeypatch, 403, ["/job/USA-Remote/Other_WD2292810"], total=45)
    assert expiry._workday_alive(WD_URL) is None
    _wd(monkeypatch, 403, [], search_status=500)
    assert expiry._workday_alive(WD_URL) is None


def test_workday_other_403_is_unknown(monkeypatch):
    monkeypatch.setattr(expiry.requests, "get", lambda url, **kw: _WDResp(403, {"errorCode": "X1"}))
    assert expiry._workday_alive(WD_URL) is None


def test_workday_requisition_id_parser():
    for path, req in [("A/B_WD229281-1", "WD229281"), ("A/B_JR-163358-1", "JR-163358"),
                      ("A/B_R2026-2246-1", "R2026-2246"), ("A/B_NX-4907", "NX-4907"),
                      ("A/B_92601746", "92601746"), ("A/B_REQ-2024-15", "REQ-2024-15")]:
        assert expiry.WORKDAY_REQ.search(path).group(1) == req


# --- Indeed: jobspy renamed its header constant -------------------------

@pytest.mark.parametrize("name", ["api_headers", "headers"])
def test_indeed_headers_either_jobspy_name(monkeypatch, name):
    import sys
    import types
    constant = types.ModuleType("jobspy.indeed.constant")
    setattr(constant, name, {"indeed-api-key": "k"})
    constant.other = {"no": "key"}
    pkg = types.ModuleType("jobspy.indeed")
    pkg.constant = constant
    monkeypatch.setitem(sys.modules, "jobspy", types.ModuleType("jobspy"))
    monkeypatch.setitem(sys.modules, "jobspy.indeed", pkg)
    monkeypatch.setitem(sys.modules, "jobspy.indeed.constant", constant)
    assert expiry.indeed_headers() == {"indeed-api-key": "k", "indeed-co": "US", "indeed-locale": "en-US"}


def test_indeed_headers_need_the_api_key(monkeypatch):
    import sys
    import types
    constant = types.ModuleType("jobspy.indeed.constant")
    constant.headers = {"Host": "www.indeed.com"}
    pkg = types.ModuleType("jobspy.indeed")
    pkg.constant = constant
    monkeypatch.setitem(sys.modules, "jobspy", types.ModuleType("jobspy"))
    monkeypatch.setitem(sys.modules, "jobspy.indeed", pkg)
    monkeypatch.setitem(sys.modules, "jobspy.indeed.constant", constant)
    assert expiry.indeed_headers() is None


def test_indeed_headers_found_in_installed_jobspy():
    pytest.importorskip("jobspy")
    assert "indeed-api-key" in (expiry.indeed_headers() or {})


# Two looks before a closure (2026-12-15)

BOARDS = {"ats_boards": [{"provider": "greenhouse", "board": "acme", "company": "Acme"},
                         {"provider": "greenhouse", "board": "other", "company": "Other"}]}


def gh(n, title="Role", company="Acme"):
    return Job(title=title, company=company, location="US", source="greenhouse",
               url=f"https://boards.greenhouse.io/x/jobs/{n}00000")


def stored(j):
    return {"title": j.title, "company": j.company, "location": j.location, "url": j.url,
            "source": j.source, "active": True}


def ago(hours):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(expiry.STAMP)


def pending(hours, source="greenhouse"):
    return {"missing_since": ago(hours), "missing_source": source}


@pytest.fixture
def two_looks(monkeypatch):
    monkeypatch.setattr(expiry, "CONFIRM_HOURS", 12)
    health.record("greenhouse:acme", ok=True, count=9)


def test_a_posting_closes_on_the_second_miss_not_the_first(two_looks):
    seen = {"a": stored(gh(1))}
    assert expiry.sweep(seen, [], BOARDS) == [] and seen["a"]["active"]
    assert expiry.sweep(seen, [], BOARDS) == [], "a second run the same day is not a second look"
    seen["a"]["missing_since"] = ago(13)
    assert expiry.sweep(seen, [], BOARDS) == [seen["a"]]
    assert not seen["a"]["active"] and "missing_since" not in seen["a"]


def test_a_posting_seen_again_starts_over(two_looks):
    seen = {"a": {**stored(gh(1)), **pending(13)}}
    expiry.sweep(seen, [gh(1)], BOARDS)
    assert "missing_since" not in seen["a"] and seen["a"]["active"]


def test_a_renamed_posting_is_not_missing(two_looks):
    """XCimer, 2026-12-05: "Head of PMO" became "VP of Programs"."""
    seen = {"a": {**stored(gh(1, "Head of PMO")), **pending(13)}}
    assert expiry.sweep(seen, [gh(1, "VP of Programs")], BOARDS) == []
    assert "missing_since" not in seen["a"]


def test_only_the_records_own_board_must_have_answered(two_looks):
    health.record("greenhouse:other", ok=False, error="503")
    seen = {"a": {**stored(gh(1)), **pending(13)},
            "b": {**stored(gh(2, company="Other")), **pending(13)}}
    assert expiry.sweep(seen, [], BOARDS) == [seen["a"]]
    assert seen["b"]["active"] and seen["b"]["missing_since"], "a failed board proves nothing either way"


def test_a_board_not_fetched_this_run_closes_nothing(two_looks):
    seen = {"b": {**stored(gh(2, company="Other")), **pending(999)}}
    assert expiry.sweep(seen, [], BOARDS) == []


def test_an_empty_board_must_stay_empty_for_a_week(two_looks):
    health._current["greenhouse:acme"]["count"] = 0
    seen = {"a": {**stored(gh(1)), **pending(100)}}
    assert expiry.sweep(seen, [], BOARDS) == []
    seen["a"]["missing_since"] = ago(7 * 24 + 1)
    assert expiry.sweep(seen, [], BOARDS) == [seen["a"]]


def test_a_board_that_loses_most_of_its_postings_at_once_waits_a_week(two_looks):
    seen = {str(n): stored(gh(n, f"Role {n}")) for n in range(1, 8)}
    raw = [gh(1, "Role 1"), gh(2, "Role 2")]
    expiry.sweep(seen, raw, BOARDS)
    for r in seen.values():
        if r.get("missing_since"):
            r["missing_since"] = ago(100)
    assert expiry.sweep(seen, raw, BOARDS) == [], "the wait set on the first look stays"
    for r in seen.values():
        if r.get("missing_since"):
            r["missing_since"] = ago(7 * 24 + 1)
    assert len(expiry.sweep(seen, raw, BOARDS)) == 5


def test_ordinary_closures_over_two_days_raise_no_alarm(two_looks, monkeypatch):
    """Three of ten on Monday and three on Tuesday is six of ten missing,
    but never most of a board at once; the probes' guard counts alike."""
    seen = {str(n): stored(gh(n, f"Role {n}")) for n in range(1, 11)}
    seen |= {f"a{n}": rec("amazon", url=str(n)) for n in range(1, 11)}
    for n in (1, 2, 3):
        seen[str(n)] |= pending(13)
        seen[f"a{n}"] |= pending(13, "amazon")
    monkeypatch.setattr(expiry, "SUSPECT_MIN", 3)
    monkeypatch.setitem(expiry.PROBES, "amazon", lambda r: int(r["url"]) > 6)
    closed = expiry.sweep(seen, [gh(n, f"Role {n}") for n in range(7, 11)], BOARDS)
    assert len(closed) == 6
    assert all(not seen[k]["active"] for k in ("1", "2", "3", "a1", "a2", "a3"))


def test_no_answer_neither_counts_nor_clears(two_looks, monkeypatch):
    monkeypatch.setitem(expiry.PROBES, "amazon", lambda r: None)
    monkeypatch.setattr(expiry, "_indeed_expired", lambda keys: None)
    seen = {"a": {**rec("amazon"), **pending(13, "amazon")},
            "i": {**rec("indeed", url="https://www.indeed.com/viewjob?jk=aaaaaaaaaaaaaaaa"), **pending(13, "indeed")}}
    assert expiry.sweep(seen, [], {}) == []
    assert all(r["missing_since"] for r in seen.values())


@pytest.mark.parametrize("first", [12, 19])
def test_a_fault_that_spreads_over_two_days_closes_nothing(two_looks, monkeypatch, first):
    broken = {"n": first}
    monkeypatch.setitem(expiry.PROBES, "paradox", lambda r: int(r["url"]) > broken["n"])
    seen = {str(n): rec("paradox", url=str(n)) for n in range(1, 41)}
    expiry.sweep(seen, [], {})
    for r in seen.values():
        if r.get("missing_since"):
            r["missing_since"] = ago(13)
    broken["n"] = 40
    assert expiry.sweep(seen, [], {}) == []


def test_indeed_clears_its_own_mark_whatever_the_employer_link_says(two_looks, monkeypatch, indeed_live):
    monkeypatch.setattr(expiry.requests, "get", lambda url, **k: (_ for _ in ()).throw(OSError("down")))
    seen = {"own": {**indeed(1, NRG_LINK), **pending(400, "indeed")},
            "link": {**indeed(2, NRG_LINK), **pending(400, "indeed via successfactors-portal")}}
    assert expiry.sweep(seen, [], {}) == []
    assert "missing_since" not in seen["own"], "Indeed lists it again"
    assert "missing_since" in seen["link"], "the employer's page has not answered"


def test_a_company_that_moved_to_another_provider_keeps_its_roles_open(two_looks):
    moved = Job(title="Role", company="Acme", location="US", source="ashby", url="https://jobs.ashbyhq.com/acme/1")
    seen = {"a": {**stored(gh(1)), **pending(13)}}
    assert expiry.sweep(seen, [moved], BOARDS) == [] and "missing_since" not in seen["a"]


def test_a_record_that_changed_source_or_was_archived_starts_over(two_looks):
    seen = {"moved": {**stored(gh(1)), **pending(13, "indeed")},
            "archived": {**stored(gh(2, "Other role")), **pending(13), "active": False, "lowscore": True}}
    assert expiry.sweep(seen, [], BOARDS) == []
    assert seen["moved"]["missing_source"] == "greenhouse" and "missing_since" not in seen["archived"]


def test_an_indeed_copy_does_not_keep_a_removed_board_posting_open(two_looks):
    copy = Job(title="Role", company="Acme", location="US", source="indeed", url="https://indeed.com/viewjob?jk=1")
    seen = {copy.job_id: {**stored(gh(1)), **pending(13)}}
    assert len(expiry.sweep(seen, [copy], BOARDS)) == 1


def test_probes_need_a_second_look_and_one_cache_is_one_look(two_looks, monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    monkeypatch.setitem(expiry.PROBES, "workday", lambda r: False)
    monkeypatch.setitem(expiry.PROBES, "amazon", lambda r: r["url"] != "gone")
    monkeypatch.setattr(expiry, "workday_cache_time", lambda: now - timedelta(hours=40))
    seen = {"w": rec("workday"), "gone": rec("amazon", url="gone"),
            "back": {**rec("amazon", url="back"), **pending(13, "amazon")}}
    assert expiry.sweep(seen, [], {}) == []
    assert "missing_since" not in seen["back"]
    assert expiry.sweep(seen, [], {}) == [], "the same Workday cache read again"
    monkeypatch.setattr(expiry, "workday_cache_time", lambda: now - timedelta(hours=16))
    assert expiry.sweep(seen, [], {}) == [seen["w"]]


def test_expired_indeed_copy_stays_open_while_the_employer_lists_it(monkeypatch):
    # Flex's Axiom roles, 2026-12-17: Indeed dropped them, their Workday
    # postings stayed up, and the closed records could not reopen.
    monkeypatch.setattr(expiry, "_indeed_expired", lambda keys: {k: True for k in keys})
    verdicts = {}
    monkeypatch.setattr(expiry, "workday_cached_alive", verdicts.get)
    monkeypatch.setitem(expiry.PROBES, "workday", lambda r: verdicts.get(r["url"]))
    own = "https://x.wd1.myworkdayjobs.com/en-US/Careers/job/USA-Remote/AI-Pods_WD234945"

    def indeed_rec(jk, **kw):
        return rec("indeed", url=f"https://www.indeed.com/viewjob?jk={jk * 16}", company="Flex",
                   apply_url=own, apply_url_own=True, **kw)

    seen = {"listed": indeed_rec("a", missing_since="2026-12-16T22:13:23Z",
                                 missing_source="indeed", missing_hours=12),
            "gone": rec("indeed", url="https://www.indeed.com/viewjob?jk=" + "b" * 16)}
    workday_copy = Job(title="Director, Power", company="Flex", location="US", source="workday",
                       url=own.replace("/Careers/", "/AXIOM_Careers/"))
    indeed_copy = Job(title="Director, Power", company="Acme", location="US", source="indeed",
                      url="https://www.indeed.com/viewjob?jk=" + "b" * 16)
    assert expiry.sweep(seen, [workday_copy, indeed_copy], {}) == [seen["gone"]]
    assert seen["listed"]["active"] is True and "missing_since" not in seen["listed"]

    # Not when the cache found the record's own Workday page gone: the
    # search can still list it under another site.
    verdicts[own] = False
    assert expiry.sweep(seen, [workday_copy], {}) == [seen["listed"]]

    # Not when another open record holds the opening: the listing goes to
    # that one, and this copy would never get the employer's link.
    verdicts.clear()
    seen = {"copy": indeed_rec("c"), "twin": rec("workday", url=workday_copy.url, company="Flex")}
    assert expiry.sweep(seen, [workday_copy], {}) == [seen["copy"]]


def test_expired_indeed_copy_stays_open_while_its_own_employer_page_is_up(monkeypatch):
    # Xcel, 2026-12-17: the Workday search did not list the posting, but
    # its own page, the record's apply link, was live.
    monkeypatch.setattr(expiry, "_indeed_expired", lambda keys: {k: True for k in keys})
    own = "https://xcel.wd1.myworkdayjobs.com/External/job/Denver/Siting-Agent_JR117831-1"
    verdicts = {own: True}
    monkeypatch.setitem(expiry.PROBES, "workday", lambda r: verdicts.get(r["url"]))
    seen = {"a": rec("indeed", url="https://www.indeed.com/viewjob?jk=" + "a" * 16,
                     company="Xcel", apply_url=own, apply_url_own=True)}
    assert expiry.sweep(seen, [], {}) == [] and seen["a"]["active"] is True

    # No answer from the page, and no listing: Indeed's word stands.
    verdicts.clear()
    assert expiry.sweep(seen, [], {}) == [seen["a"]]

    # A stale wait from the page's own check is cleared when it is seen up.
    verdicts[own] = True
    seen["a"].pop("closed")
    seen["a"].update(active=True, missing_since="2026-12-01T00:00:00Z", missing_source="indeed via workday",
                     missing_hours=12)
    assert expiry.sweep(seen, [], {}) == [] and "missing_since" not in seen["a"]

    # Only Workday's page answer holds one open.
    amazon = "https://www.amazon.jobs/en/jobs/123456"
    monkeypatch.setitem(expiry.PROBES, "amazon", lambda r: True)
    seen = {"c": rec("indeed", url="https://www.indeed.com/viewjob?jk=" + "c" * 16,
                     apply_url=amazon, apply_url_own=True)}
    assert expiry.sweep(seen, [], {}) == [seen["c"]]

    # A borrowed apply link (not the record's own) says nothing.
    seen = {"b": rec("indeed", url="https://www.indeed.com/viewjob?jk=" + "b" * 16,
                     company="Xcel", apply_url=own, apply_url_own=False)}
    verdicts[own] = True
    assert expiry.sweep(seen, [], {}) == [seen["b"]]


def test_a_closed_linkedin_copy_stays_open_while_the_employer_lists_it(monkeypatch):
    monkeypatch.setitem(expiry.PROBES, "linkedin", lambda r: False)
    monkeypatch.setattr(expiry.time, "sleep", lambda s: None)
    own = "https://careers-delta-americas.icims.com/jobs/1290/product-manager/job"
    seen = {"li": rec("linkedin", url="https://www.linkedin.com/jobs/view/42", company="Delta Electronics Americas",
                      apply_url=own, apply_url_own=True, missing_since="2026-12-16T22:13:23Z",
                      missing_source="linkedin", missing_hours=12)}
    listed = Job(title="Director, Power", company="Delta Electronics Americas", location="US",
                 source="icims", url=own)
    assert expiry.sweep(seen, [listed], {}) == []
    assert seen["li"]["active"] is True
    assert expiry.sweep(seen, [], {}) == [seen["li"]], "closes once the employer no longer lists it"
