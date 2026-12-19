"""Model-free tests for finding direct boards from employer apply links.

Run: python -m pytest -q tests
"""
import json

import pytest

from src import discovery, notify, state
from src.models import Job


# --- reading a board off an apply link --------------------------------

@pytest.mark.parametrize("url,kind,entry", [
    # Real links Indeed passed through on 2026-09-24.
    ("https://talenenergy.wd1.myworkdayjobs.com/en-US/TalenCareers/job/Houston-TX/Director_R1",
     "workday_boards", {"host": "talenenergy.wd1.myworkdayjobs.com",
                        "tenant": "talenenergy", "site": "TalenCareers"}),
    ("https://aep.wd1.myworkdayjobs.com/AEPCareerSite/job/Ft-Wayne-IN/Mechanic_R19418",
     "workday_boards", {"host": "aep.wd1.myworkdayjobs.com",
                        "tenant": "aep", "site": "AEPCareerSite"}),
    ("https://iberdrola.wd3.myworkdayjobs.com/en-US/Iberdrola/job/Orange/Supervisor_R1",
     "workday_boards", {"host": "iberdrola.wd3.myworkdayjobs.com",
                        "tenant": "iberdrola", "site": "Iberdrola"}),
    ("https://job-boards.greenhouse.io/Aligned/jobs/123",
     "ats_boards", {"provider": "greenhouse", "board": "aligned"}),
    ("https://boards.greenhouse.io/embed/job_app?for=veir&token=55",
     "ats_boards", {"provider": "greenhouse", "board": "veir"}),
    ("https://jobs.lever.co/acme/abc-123/apply",
     "ats_boards", {"provider": "lever", "board": "acme"}),
    ("https://jobs.ashbyhq.com/crusoe/9f1e",
     "ats_boards", {"provider": "ashby", "board": "crusoe"}),
])
def test_board_from_apply_link(url, kind, entry):
    got = discovery.board_from_url(url, "Acme")
    assert got == (kind, {**entry, "company": "Acme"})


@pytest.mark.parametrize("url", [
    "", "https://www.indeed.com/viewjob?jk=1",
    "https://careers.example.com/job/123",
    "https://talenenergy.wd1.myworkdayjobs.com/en-US/job/Houston-TX/x",  # no site
])
def test_links_we_cannot_read_give_no_board(url):
    assert discovery.board_from_url(url, "Acme") is None


def test_verify_linked_needs_one_known_role(monkeypatch):
    entry = {"provider": "lever", "board": "acme", "company": "Acme"}
    monkeypatch.setattr(discovery, "board_titles",
                        lambda k, e, known: ["Director, Origination", "Technician"])
    assert discovery.verify_linked("ats_boards", entry, ["Director, Origination"])
    assert not discovery.verify_linked("ats_boards", entry, ["Plant Manager"])

    def boom(*a):
        raise RuntimeError("404")
    monkeypatch.setattr(discovery, "board_titles", boom)
    assert not discovery.verify_linked("ats_boards", entry, ["Director, Origination"])


# --- stated names that only contain ours -----------------------------

def test_a_contained_name_needs_a_shared_role(monkeypatch):
    """Live misfires on 2026-09-25: both boards state a name contained in
    ours, and neither lists anything the company posts."""
    monkeypatch.setattr(discovery, "board_name", lambda p, s: "NATIONAL")
    pr_firm = ["Director, Corporate Communications", "Director, Public Affairs"]
    assert not discovery.identifies("greenhouse", "national", "National Grid",
                                    pr_firm, ["Director, Grid Modernization"])
    monkeypatch.setattr(discovery, "board_name", lambda p, s: "Clearway Group")
    assert not discovery.identifies("greenhouse", "clearway", "Clearway Energy",
                                    ["Vacant Property Inspector"], ["Director, Origination"])

    # A legal-name difference with a role in common still identifies.
    monkeypatch.setattr(discovery, "board_name", lambda p, s: "Bitdeer")
    assert discovery.identifies("greenhouse", "bitdeer", "Bitdeer Technologies Group",
                                ["Data Center Manager"], ["Data Center Manager"])


# --- the run ----------------------------------------------------------

TALEN = "https://talenenergy.wd1.myworkdayjobs.com/en-US/TalenCareers/job/X/Dir_R1"


def rec(company, title, score=90, apply_url="", source="indeed"):
    return {"company": company, "title": title, "score": score,
            "source": source, "active": True, "apply_url": apply_url}


@pytest.fixture
def attempts(tmp_path, monkeypatch):
    path = tmp_path / "discovery_attempts.json"
    monkeypatch.setattr(discovery, "ATTEMPTS_FILE", path)
    monkeypatch.setattr(discovery, "discover", lambda c, t: None)  # no guessing
    return path


def test_linked_board_is_wired_as_workday(attempts, monkeypatch):
    monkeypatch.setattr(discovery, "verify_linked", lambda k, e, t: True)
    seen = {"1": rec("Talen Energy", "Director, Development", apply_url=TALEN)}
    found, unresolved = discovery.run(seen, {"indeed_company_watch": ["Talen Energy"]})
    assert unresolved == []
    assert found[0]["kind"] == "workday_boards"
    assert found[0]["entry"]["site"] == "TalenCareers"
    assert found[0]["board"] == "talenenergy/TalenCareers"


def test_failed_probe_is_reported_and_remembered(attempts, monkeypatch):
    monkeypatch.setattr(discovery, "verify_linked", lambda k, e, t: False)
    seen = {"1": rec("Talen Energy", "Director, Development", apply_url=TALEN),
            "2": rec("Talen Energy", "Plant Manager", score=75)}
    found, unresolved = discovery.run(seen, {})
    assert found == []
    assert unresolved == [{"company": "Talen Energy", "score": 90,
                           "title": "Director, Development"}]
    saved = json.loads(attempts.read_text())["talen energy"]
    assert saved["boards"] == ["workday:talenenergy.wd1.myworkdayjobs.com/talencareers"]

    # Same evidence next run: waits out RETRY_DAYS, so no repeat report.
    assert discovery.run(seen, {}) == ([], [])

    # A posting linking a board not yet tried is new evidence.
    seen["3"] = rec("Talen Energy", "VP Origination",
                    apply_url="https://jobs.lever.co/talen/1")
    _, unresolved = discovery.run(seen, {})
    assert [u["company"] for u in unresolved] == ["Talen Energy"]


def test_a_failed_link_is_retried_after_the_wait(attempts, monkeypatch):
    monkeypatch.setattr(discovery, "verify_linked", lambda k, e, t: False)
    seen = {"1": rec("Talen Energy", "Director, Development", apply_url=TALEN)}
    discovery.run(seen, {})
    saved = json.loads(attempts.read_text())
    saved["talen energy"]["date"] = "2000-01-01"
    attempts.write_text(json.dumps(saved))
    checked = []
    monkeypatch.setattr(discovery, "verify_linked", lambda k, e, t: checked.append(e) or True)
    found, _ = discovery.run(seen, {})
    assert checked and found[0]["company"] == "Talen Energy"


def test_retry_memory_uses_the_whole_name(attempts):
    """A failed probe for one "American ..." company must not silence another."""
    discovery.run({"1": rec("American Electric Power", "Director, Projects")}, {})
    _, unresolved = discovery.run({"2": rec("American Tower", "Director, Energy")}, {})
    assert [u["company"] for u in unresolved] == ["American Tower"]


def test_old_first_word_entries_are_dropped(attempts):
    attempts.write_text(json.dumps({"american": "2099-01-01"}))
    _, unresolved = discovery.run({"1": rec("American Electric Power", "Director")}, {})
    assert unresolved, "a legacy entry must not block the company"


def test_link_to_an_already_tracked_board_is_covered(attempts, monkeypatch):
    monkeypatch.setattr(discovery, "verify_linked",
                        lambda *a: pytest.fail("a tracked board needs no check"))
    config = {"workday_boards": [{"host": "iberdrola.wd3.myworkdayjobs.com",
                                  "tenant": "iberdrola", "site": "Iberdrola",
                                  "company": "Iberdrola"}]}
    link = "https://iberdrola.wd3.myworkdayjobs.com/en-US/Iberdrola/job/X/Y_R1"
    found, unresolved = discovery.run({"1": rec("Avangrid", "Director", apply_url=link)},
                                      config)
    assert (found, unresolved) == ([], [])


def test_companies_with_a_direct_posting_are_not_candidates(attempts):
    seen = {"1": rec("Acme", "Director", source="indeed"),
            "2": rec("Acme", "Manager", source="greenhouse")}
    assert discovery.run(seen, {}) == ([], [])


# --- apply links reach state ------------------------------------------

def test_apply_link_is_stored_and_backfilled():
    job = Job("Director", "Talen Energy", "Houston, TX", "https://indeed.com/1",
              "indeed", apply_url=TALEN)
    seen: dict = {}
    state.split_new([job], seen)
    assert seen[job.job_id]["apply_url"] == TALEN

    seen[job.job_id]["apply_url"] = ""        # a record stored before the field
    state.split_new([job], seen)
    assert seen[job.job_id]["apply_url"] == TALEN


# --- digest -----------------------------------------------------------

def test_unresolved_boards_show_in_any_digest():
    # Each company is probed once per 30 days, so its run is its one mention.
    body = notify.build_digest([], health_summary=[],
                               unresolved=[{"company": "SRP", "score": 75, "title": "Origination"}])
    assert "SRP" in body and "75" not in body


def test_digest_lists_unresolved_best_first():
    body = notify.build_digest(
        [], health_summary=[],
        unresolved=[{"company": "SRP", "score": 75, "title": "Origination"},
                    {"company": "RWE", "score": 90, "title": "Project Dev Manager"}])
    assert "No careers page found" in body and "75" not in body
    assert "name one in chat" not in body
    assert body.index("RWE") < body.index("SRP")


def test_footer_link_is_not_glued_to_markdown():
    body = notify.build_digest([], health_summary=[])
    assert f"]({notify.dashboard_url()})" in body.splitlines()[-1]
    assert f"{notify.dashboard_url()}_" not in body


def test_pages_404_sends_mangled_links_to_the_board():
    from pathlib import Path
    from src.dashboard import REPO
    page = (Path(__file__).parent.parent / "docs" / "404.html").read_text()
    owner, _, name = REPO.partition("/")
    assert page.count(f"https://{owner}.github.io/{name}/") == 3   # refresh, script, link


# --- Workday posted dates ---------------------------------------------

def test_workday_posted_on_becomes_a_date():
    from datetime import datetime, timedelta, timezone
    from src.sources.workday import posted_date
    day = lambda n: (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d")
    assert posted_date("Posted Today") == day(0)
    assert posted_date("Posted Yesterday") == day(1)
    assert posted_date("Posted 4 Days Ago") == day(4)
    assert posted_date("Posted 30+ Days Ago") == ""   # no date to give
    assert posted_date("") == ""


# --- QA pass 2026-10-29 -----------------------------------------------

def test_company_key_keeps_generic_first_words_apart():
    from src.util import company_key
    assert company_key("Black & Veatch") != company_key("Black Hills Corporation")
    assert company_key("National Grid") != company_key("National Power, LLC")
    assert company_key("Vantage Data Centers") == company_key("Vantage")
    assert company_key("Hitachi Energy") == company_key("Hitachi")
    assert company_key("Black and Veatch") == company_key("Black & Veatch")
    assert company_key("American Electric Power (AEP)") == company_key("American Electric Power Service")
    assert company_key("The Boeing Company") == company_key("Boeing")


def test_a_new_employer_with_a_shared_first_word_is_not_swallowed():
    from src import state
    seen: dict = {}
    bv = Job("Project Manager", "Black & Veatch", "Kansas City, MO", "https://x/1", "indeed")
    bh = Job("Project Manager", "Black Hills Corporation", "Rapid City, SD", "https://x/2", "indeed")
    state.split_new([bv], seen)
    assert [j.job_id for j in state.split_new([bh], seen)] == [bh.job_id]


def test_a_relisted_posting_reopens_but_a_stale_aggregator_copy_does_not():
    from src import state
    seen: dict = {}
    job = Job("Director", "Acme", "Denver, CO", "https://jobs.lever.co/acme/1", "lever")
    state.split_new([job], seen)
    seen[job.job_id].update(active=False, closed="2026-01-01")
    copy = Job("Director", "Acme", "Austin, TX", "https://www.indeed.com/viewjob?jk=9", "indeed")
    state.split_new([copy], seen)
    assert not seen[job.job_id]["active"], "an aggregator's word never reopens a posting"
    state.split_new([job], seen)
    assert seen[job.job_id]["active"] and "closed" not in seen[job.job_id]
    seen[job.job_id].update(active=False, closed="2026-01-01", owner_closed=True)
    state.split_new([job], seen)
    assert not seen[job.job_id]["active"], "the owner's closed verdict stands"


def test_prune_keeps_open_postings_however_old():
    from src import state
    seen = {"old-open": {"first_seen": "2025-01-01", "active": True},
            "old-closed": {"first_seen": "2025-01-01", "active": False, "closed": "2025-02-01"},
            "recently-closed": {"first_seen": "2025-01-01", "active": False, "closed": "2099-01-01"}}
    assert set(state.prune(seen, 180)) == {"old-open", "recently-closed"}


def test_digest_escapes_brackets_cut_titles_and_blank_companies():
    r = {"title": "Senior Project Engineer [Hybride] | Senior Project Engineer [Hybrid] Extra",
         "company": "", "location": "Denver, CO", "url": "https://x/1", "band": "possible",
         "score": 55, "first_seen": "2026-10-01", "active": True}
    body = notify.build_digest([r], health_summary=[], window_hours=48)
    line = next(ln for ln in body.splitlines() if ln.startswith("- [Senior"))
    assert "\\[Hybr" in line and "· ·" not in line and line.endswith("Denver, CO")
    assert "since the last digest" in body, "a window past a day is since the last digest"


def test_one_quiet_board_is_not_a_source_issue():
    health = [{"source": "workday:blackstone", "status": "empty", "error": None, "last_results": None},
              {"source": "greenhouse:veir", "status": "failed", "error": "403", "last_results": None},
              {"source": "indeed", "status": "empty", "error": None, "last_results": None}]
    body = notify.build_digest([], health_summary=health)
    health.append({"source": "jobspy:indeed", "status": "empty", "error": None, "last_results": None})
    body = notify.build_digest([], health_summary=health)
    assert "blackstone" not in body and "greenhouse:veir" in body and "`indeed`" in body
    assert "jobspy:indeed" in body, "an empty job-site feed is a likely block"


def test_relisting_after_the_owner_closed_it_is_a_new_opening():
    from src import state
    seen: dict = {}
    den = Job("Project Manager", "Acme", "Denver, CO", "https://jobs.lever.co/acme/1", "lever")
    state.split_new([den], seen)
    seen[den.job_id].update(active=False, closed="2026-01-01", owner_closed=True)
    aus = Job("Project Manager", "Acme", "Austin, TX", "https://jobs.lever.co/acme/2", "lever")
    assert [j.job_id for j in state.split_new([aus], seen)] == [aus.job_id]


def test_a_search_and_probe_source_never_reopens():
    from src import state
    seen: dict = {}
    job = Job("Director", "Acme", "Denver, CO", "https://acme.wd1.myworkdayjobs.com/x/job/1", "workday")
    state.split_new([job], seen)
    seen[job.job_id].update(active=False, closed="2026-01-01")
    state.split_new([job], seen)
    assert not seen[job.job_id]["active"], "its own probe found it gone; the search index lags"


def test_city_and_state_employers_keep_apart():
    from src.util import company_key
    assert company_key("City of Austin") != company_key("City of Denver")
    assert company_key("New York Power Authority") != company_key("New York Independent System Operator")


def test_a_board_that_went_empty_recently_is_still_a_source_issue():
    from datetime import date
    today = date.today().isoformat()
    body = notify.build_digest([], health_summary=[
        {"source": "greenhouse:veir", "status": "empty", "error": None, "last_results": today}])
    assert "greenhouse:veir" in body


def test_a_provider_wide_failure_is_one_loud_line():
    health = [{"source": f"workday:b{i}", "status": "failed", "last_results": "2026-11-15",
               "error": f"429 Client Error: Too Many Requests for url: https://b{i}.wd1/x"} for i in range(5)]
    health.append({"source": "workday:ok", "status": "ok", "error": None, "last_results": "2026-11-28"})
    body = notify.build_digest([], health_summary=health)
    assert "**`workday`: 5 of 6 boards failed** (429 Client Error: Too Many Requests)" in body
    assert "workday:b1" not in body and "last results 2026-11-15" in body


def test_a_few_failed_boards_keep_their_own_lines():
    health = [{"source": f"greenhouse:b{i}", "status": "failed", "last_results": None,
               "error": "404 Not Found"} for i in range(4)]
    health += [{"source": f"greenhouse:ok{i}", "status": "ok", "error": None, "last_results": "x"} for i in range(18)]
    body = notify.build_digest([], health_summary=health)
    assert "greenhouse:b2" in body and "boards failed" not in body

def test_company_key_merges_axiom_with_flex():
    from src.util import company_key
    assert company_key("Axiom Solutions International, Inc.") == company_key("Flex (Axiom)")
    assert company_key("Axiom Solutions International, Inc.") == company_key("Flex")
    assert company_key("Axiom Space") != company_key("Flex")


def test_workday_public_url_moves_aliased_site_only():
    from src.util import workday_public_url
    boards = [{"host": "flextronics.wd1.myworkdayjobs.com", "tenant": "flextronics",
               "site": "Careers", "site_aliases": ["flextronics"]},
              {"host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "External"}]
    tail = "/job/USA-Remote/Global-Product-Line-Manager----Modular_WD230494-3"
    assert (workday_public_url("https://flextronics.wd1.myworkdayjobs.com/en-US/flextronics" + tail, boards)
            == "https://flextronics.wd1.myworkdayjobs.com/en-US/Careers" + tail)
    # No locale segment, and an apply-flow tail, are kept as they are.
    assert (workday_public_url("https://flextronics.wd1.myworkdayjobs.com/flextronics" + tail + "/apply", boards)
            == "https://flextronics.wd1.myworkdayjobs.com/Careers" + tail + "/apply")
    for same in ("https://flextronics.wd1.myworkdayjobs.com/en-US/Careers" + tail,
                 "https://flextronics.wd1.myworkdayjobs.com/en-US/Other" + tail,
                 "https://acme.wd5.myworkdayjobs.com/en-US/acme" + tail,
                 "https://other.wd1.myworkdayjobs.com/en-US/flextronics" + tail,
                 "https://www.indeed.com/viewjob?jk=6721a9b030c7a8d4", ""):
        assert workday_public_url(same, boards) == same
    # Host and site match without case.
    assert (workday_public_url("https://Flextronics.wd1.myworkdayjobs.com/en-us/Flextronics" + tail, boards)
            == "https://Flextronics.wd1.myworkdayjobs.com/en-us/Careers" + tail)


def _jobspy_source(monkeypatch, scrape_jobs):
    """The Indeed source with its search call replaced. The CI test job
    installs no jobspy, so a stand-in package lets the module import; the
    search function is then patched on the module itself, which monkeypatch
    restores, so the tests pass in any order."""
    import importlib
    import sys
    import types
    if "src.sources.jobspy_source" not in sys.modules:
        monkeypatch.setitem(sys.modules, "jobspy", types.SimpleNamespace(scrape_jobs=None))
    module = importlib.import_module("src.sources.jobspy_source")
    monkeypatch.setattr(module, "scrape_jobs", scrape_jobs)
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    return module


def test_indeed_fetch_moves_aliased_workday_apply_links(monkeypatch):
    import pytest
    # The CI test job installs no pandas or jobspy; the daily run does.
    pd = pytest.importorskip("pandas")
    tail = "/job/USA-Remote/Global-Product-Line-Manager----Modular_WD230494-3"
    frame = pd.DataFrame([{"title": "Global Product Line Manager - Modular",
                           "company": "Axiom Solutions International, Inc.",
                           "location": "Remote, US", "site": "indeed",
                           "job_url": "https://www.indeed.com/viewjob?jk=6721a9b030c7a8d4",
                           "job_url_direct": "https://flextronics.wd1.myworkdayjobs.com/en-US/flextronics" + tail,
                           "description": "", "date_posted": "2026-12-14"}])
    jobspy_source = _jobspy_source(monkeypatch, lambda **kw: frame)
    config = {"indeed_company_watch": ["Axiom Solutions International"],
              "search_terms": ["data center power"], "sites": ["indeed"],
              "workday_boards": [{"host": "flextronics.wd1.myworkdayjobs.com", "tenant": "flextronics",
                                  "site": "Careers", "site_aliases": ["flextronics"]}]}
    jobs = jobspy_source.fetch(config)
    assert len(jobs) == 2   # one from the company watch, one from the term search
    assert {j.apply_url for j in jobs} == {"https://flextronics.wd1.myworkdayjobs.com/en-US/Careers" + tail}


def test_indeed_search_terms_add_job_board_searches_only(monkeypatch):
    import pytest
    pd = pytest.importorskip("pandas")
    asked = []

    def scrape_jobs(**kw):
        asked.append((kw["site_name"][0], kw["search_term"]))
        return pd.DataFrame([])

    jobspy_source = _jobspy_source(monkeypatch, scrape_jobs)
    from src import health
    monkeypatch.setattr(health, "_current", {})
    config = {"search_terms": ["data center power", "data center energy"],
              "sites": ["indeed", "google"],
              "indeed_search_terms": ["modular data center", " Data Center Power "]}
    jobspy_source.fetch(config)
    # Shared phrases go to every site; an extra phrase goes to Indeed once,
    # and a phrase already in the shared list is not searched again.
    assert asked == [("indeed", "data center power"), ("google", "data center power"),
                     ("indeed", "data center energy"), ("google", "data center energy"),
                     ("indeed", "modular data center")]
    assert config["search_terms"] == ["data center power", "data center energy"]
    # The extra phrase reports its own health; the shared ones share a key.
    assert set(health._current) == {"jobspy:indeed", "jobspy:google", "jobspy:indeed:modular data center"}
    asked.clear()
    for bad in (None, "modular data center"):
        jobspy_source.fetch({**config, "sites": ["indeed"], "indeed_search_terms": bad})
    assert [t for _, t in asked] == ["data center power", "data center energy",
                                     "data center power", "data center energy", "modular data center"]


def test_a_reopened_good_fit_is_marked_in_the_digest():
    from src import notify
    r = {"title": "VP of Programs", "company": "XCimer", "band": "strong", "score": 75, "url": "https://x/1",
         "location": "Denver, CO", "first_seen_at": "2026-11-01T00:00:00Z", "reopened_at": "2026-12-06T01:00:00Z"}
    assert "open again" in notify.build_digest([r], health_summary=[])
    assert "open again" not in notify.build_digest([{**r, "reopened_at": ""}], health_summary=[])
    new = {**r, "title": "New Role", "reopened_at": "", "date_posted": "2026-01-01"}
    assert "New Role" in notify.digest_title([r, new]) and "open again" in notify.digest_title([r])


def test_a_full_company_watch_search_is_asked_again_per_topic(monkeypatch):
    import pytest
    pd = pytest.importorskip("pandas")
    asked = []

    def rows(prefix, n):
        return pd.DataFrame([{"title": f"Role {i}", "company": "Tesla", "location": "US",
                              "job_url": f"https://www.indeed.com/viewjob?jk={prefix}{i}",
                              "description": "", "date_posted": "2026-12-18"} for i in range(n)])

    def scrape_jobs(**kw):
        q = kw["search_term"]
        asked.append(q)
        if " OR " in q:
            return rows("a", 3)              # full: depth is 3
        return rows("a", 2) if q.endswith("energy") else rows(q[-5:], 1)

    jobspy_source = _jobspy_source(monkeypatch, scrape_jobs)
    from src import health
    monkeypatch.setattr(health, "_current", {})
    config = {"indeed_company_watch": ["Tesla"], "results_per_term": 3, "sites": [], "search_terms": []}
    # Off by default: one search, reported cut.
    assert len(jobspy_source.fetch(config)) == 3
    assert len(asked) == 1
    assert health._current["indeed-watch:Tesla"]["cut"] == 1
    asked.clear()
    monkeypatch.setattr(health, "_current", {})
    jobs = jobspy_source.fetch({**config, "indeed_watch_split": True})
    assert asked == ['company:"Tesla" (energy OR power OR "data center")',
                     'company:"Tesla" energy', 'company:"Tesla" power',
                     'company:"Tesla" "data center"']
    # The union, each posting once: 3 joint, energy's 2 repeat them, +1 +1.
    assert len(jobs) == 5 and len({j.url for j in jobs}) == 5
    entry = health._current["indeed-watch:Tesla"]
    # Health counts the topic searches, none of which came back full.
    assert entry["searches"] == 3 and entry["cut"] == 0 and entry["count"] == 5


def test_a_split_watch_reports_blocked_topics_and_partial_failures(monkeypatch):
    import pytest
    pd = pytest.importorskip("pandas")
    full = pd.DataFrame([{"title": f"R{i}", "company": "Tesla", "location": "US",
                          "job_url": f"https://www.indeed.com/viewjob?jk=t{i}",
                          "description": "", "date_posted": ""} for i in range(3)])
    from src import health
    config = {"indeed_company_watch": ["Tesla"], "results_per_term": 3, "sites": [],
              "search_terms": [], "indeed_watch_split": True}
    # Every topic search empty after a full joint search: blocked, still cut.
    jobspy_source = _jobspy_source(
        monkeypatch, lambda **kw: full if " OR " in kw["search_term"] else pd.DataFrame([]))
    monkeypatch.setattr(health, "_current", {})
    assert len(jobspy_source.fetch(config)) == 3
    assert health._current["indeed-watch:Tesla"]["cut"] == 1

    # A topic search that raises keeps the joint postings, recorded as partial.
    def scrape_jobs(**kw):
        if " OR " in kw["search_term"]:
            return full
        raise ConnectionError("reset")
    jobspy_source = _jobspy_source(monkeypatch, scrape_jobs)
    monkeypatch.setattr(health, "_current", {})
    assert len(jobspy_source.fetch(config)) == 3
    entry = health._current["indeed-watch:Tesla"]
    assert entry["ok"] and entry["count"] == 3 and entry["failed"] == 1


def test_watch_depth_is_its_own_setting(monkeypatch):
    import pytest
    pd = pytest.importorskip("pandas")
    asked = []

    def scrape(**kw):
        asked.append((kw["search_term"], kw["results_wanted"]))
        return pd.DataFrame([])
    jobspy_source = _jobspy_source(monkeypatch, scrape)
    jobspy_source.fetch({"indeed_company_watch": ["Tesla"], "results_per_term": 50,
                         "watch_results_per_term": 200, "sites": ["indeed"], "search_terms": ["grid"]})
    assert asked[0][1] == 200, "the watch asks for its own depth"
    assert len(asked) > 1 and all(n == 50 for q, n in asked[1:]), "topic searches keep results_per_term"


def test_a_watch_search_of_whole_pages_short_of_its_depth_counts_as_cut(monkeypatch):
    import pytest
    pd = pytest.importorskip("pandas")
    from src import health
    asked = []

    def scrape(**kw):
        q = kw["search_term"]
        asked.append(q)
        n = 100 if " OR " in q else 3   # page 2 refused: 100 of 200 asked
        return pd.DataFrame([{"title": f"R{i}", "company": "Tesla", "location": "US",
                              "job_url": f"https://www.indeed.com/viewjob?jk={q[-4:]}{i}"} for i in range(n)])
    jobspy_source = _jobspy_source(monkeypatch, scrape)
    monkeypatch.setattr(health, "_current", {})
    config = {"indeed_company_watch": ["Tesla"], "watch_results_per_term": 200, "sites": [],
              "search_terms": []}
    jobspy_source.fetch(config)
    assert health._current["indeed-watch:Tesla"]["cut"] == 1, "100 of 200 may be a refused page"
    asked.clear()
    jobspy_source.fetch({**config, "indeed_watch_split": True})
    assert len(asked) == 4, "and it is split by topic"
    assert jobspy_source._maybe_cut(99, 200) is False and jobspy_source._maybe_cut(0, 200) is False


def test_linkedin_watch_filters_by_company_id_and_reports_failures(monkeypatch):
    import pytest
    pd = pytest.importorskip("pandas")
    from src import health
    calls = []

    def scrape(**kw):
        calls.append(kw)
        if kw["site_name"] != ["linkedin"]:
            return pd.DataFrame([])
        df = pd.DataFrame([{"title": "Staff PM, Powercore", "company": "Tesla", "location": "Palo Alto, CA",
                            "job_url": f"https://www.linkedin.com/jobs/view/{n}", "description": "SST"}
                           for n in (1, 2)])
        if kw["search_term"] == "energy":   # jobspy's way: rows so far, the reason in attrs
            df.attrs = {"errors": {"linkedin": "response status code 429"}}
        if kw["search_term"] == "product manager":   # 10 of 30, then a throttled empty page jobspy only logs
            df = pd.concat([df] * 5, ignore_index=True)
        return df
    jobspy_source = _jobspy_source(monkeypatch, scrape)
    monkeypatch.setattr(health, "_current", {})
    jobs = jobspy_source.fetch({"indeed_company_watch": [], "sites": [], "search_terms": [],
                                "linkedin_company_watch": [{"company": "Tesla", "id": 15564,
                                                            "terms": ["product manager", "energy", "grid"]}]})
    li = [c for c in calls if c["site_name"] == ["linkedin"]]
    assert all(c["linkedin_company_ids"] == [15564] and c["hours_old"] == 48
               and c["linkedin_fetch_description"] is False for c in li)
    assert len(jobs) == 2 and all(j.source == "linkedin" for j in jobs), "each posting once"
    entry = health._current["linkedin-watch:Tesla"]
    assert entry["ok"] and entry["count"] == 2 and entry["failed"] == 2, "a refusal ends the run's watch"
    assert [c["search_term"] for c in li] == ["product manager", "energy"]
    assert entry["cut"] == 2, "a refused or stalled search counts as cut"


def test_linkedin_probe(monkeypatch):
    import pytest
    from src import expiry

    class R:
        def __init__(self, code, text=""):
            self.status_code, self.text = code, text
    answers = {"1": R(200, "<p>Apply</p>"), "2": R(200, "No longer accepting applications"),
               "3": R(404), "4": R(429)}
    monkeypatch.setattr(expiry.requests, "get", lambda url, **kw: answers[url.rsplit("/", 1)[-1]])
    probe = expiry.PROBES["linkedin"]
    assert [probe({"url": f"https://www.linkedin.com/jobs/view/{n}"}) for n in "123"] == [True, False, False]
    with pytest.raises(expiry.Throttled):
        probe({"url": "https://www.linkedin.com/jobs/view/4"})
    assert probe({"url": "https://www.linkedin.com/jobs/view/staff-pm-at-tesla-3"}) is False


def test_linkedin_probes_are_few_rotated_and_stop_at_a_refusal(monkeypatch):
    from src import expiry
    monkeypatch.setattr(expiry.time, "sleep", lambda s: None)
    asked = []

    def probe(rec):
        asked.append(rec["n"])
        if rec["n"] == 4:
            raise expiry.Throttled("HTTP 429")
        return None if rec["n"] == 2 else rec["n"] != 0
    monkeypatch.setitem(expiry.PROBES, "linkedin", probe)
    recs = {f"j{n}": {"n": n, "source": "linkedin", "url": "u", "probed_at": f"2026-12-{10 + n:02d}"}
            for n in range(12)}
    recs["j5"]["probed_at"] = "2026-11-01"
    recs["j9"]["missing_since"] = "2026-12-18T04:00:00Z"
    dead = expiry.probe_dead(recs)
    assert asked == [9, 5, 0, 1, 2, 3, 4], "a second look first, then oldest checked; none after a refusal"
    assert dead["linkedin"] == {"j0"}
    assert recs["j2"]["probed_at"] != "2026-12-12", "an unclear answer still moves the rotation on"
    assert recs["j4"]["probed_at"] == "2026-12-14", "a refused probe is tried first next run"
    # Every one of five or more probed "gone": a broken probe, not five closures.
    monkeypatch.setitem(expiry.PROBES, "linkedin", lambda rec: False)
    assert expiry.probe_dead(recs)["linkedin"] == set()
