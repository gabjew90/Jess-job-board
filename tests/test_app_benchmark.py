"""The application benchmark (eval/applications.json): every submitted
application stays reachable by today's deterministic gates, and the file
stays well formed. See src/app_benchmark.py."""
import json
from pathlib import Path

import pytest

from src import app_benchmark as ab

CONFIG = json.loads(Path("config.json").read_text())
DATA = ab.load()
SEEN_FILE = Path("state/seen_jobs.json")
SEEN = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}


def test_cases_are_well_formed():
    causes = set(DATA["causes"]) or set()
    ids = [c["id"] for c in DATA["cases"]]
    assert len(ids) == len(set(ids))
    for c in DATA["cases"]:
        assert c["outcome"] in causes, c["id"]
        assert all(e["cause"] in causes for e in c.get("events", [])), c["id"]
        assert c.get("evidence"), c["id"]     # no cause without evidence


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda c: c["id"])
def test_applied_roles_reach_the_scorer_or_the_screen(case):
    """A role the owner applied to must never again be lost by a title
    exclusion or by the keyword filter with no rescue route."""
    assert ab.gate(ab.job_for(case, SEEN), CONFIG) in (ab.SCORED, ab.SCREENED)


def test_gate_outcomes():
    from src.models import Job
    cfg = {**CONFIG, "title_exclusions": ["technician"], "title_keywords": ["energy"],
           "description_keywords": [], "description_terms": [], "title_terms": [],
           "rescue_title_keywords": ["director"], "target_employers": ["Acme"],
           "leadership_title_pattern": "", "description_protected": {},
           "ats_boards": [], "workday_boards": [], "successfactors_boards": [], "career_sites": []}
    job = lambda t, c="Other": Job(title=t, company=c, location="", url="", source="")
    assert ab.gate(job("Field Technician"), cfg) == ab.EXCLUDED
    assert ab.gate(job("Energy Manager"), cfg) == ab.SCREENED
    assert ab.gate(job("Energy Manager", "Acme"), cfg) == ab.SCORED
    assert ab.gate(job("Director, Strategy"), cfg) == ab.SCREENED
    assert ab.gate(job("Accountant"), cfg) == ab.LOST


def test_ids_match_one_posting_across_paths():
    a = "https://egup.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/20285979"
    b = "https://egup.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/20285979"
    assert ab._ids(a) & ab._ids(b)


def test_pending_lists_only_unclassified_submissions(tmp_path):
    log = tmp_path / "log.md"
    log.write_text(
        "| Date | Company | Role | URL | Status | Notes |\n|---|---|---|---|---|---|\n"
        "| 2026-12-01 | A | Role A | https://x/jobs/111111 | Not submitted yet | |\n"
        "| 2026-12-02 | A | Role A | https://x/jobs/111111 | Submitted (ok) | |\n"
        "| 2026-12-03 | B | Role B | https://x/jobs/222222 | Submitted (ok) | |\n")
    cases = [{"id": "b", "url": "https://y/apply/222222", "outcome": "x"}]
    seen = {"k1": {"title": "Role A", "company": "A", "url": "https://x/jobs/111111",
                   "first_seen": "2026-11-20", "first_seen_at": "2026-11-20T00:00:00Z",
                   "band": "top", "score": 90, "scoring_fingerprint": {"at": "2026-11-20T00:05Z"}}}
    out = ab.pending(seen, {}, cases, log)
    assert [a["title"] for a in out] == ["Role A"]
    assert out[0]["applied"] == "2026-12-02"
    assert out[0]["suggested"] == "Correctly surfaced before application"
    # A remembered title-screen drop before the application is the cause.
    out = ab.pending(seen, {"k1": "2026-11-21 | v:abc | Role A @ A"}, cases, log)
    assert out[0]["suggested"] == "Rejected by title screening"
    # No record: never guessed.
    assert ab.pending({}, {}, cases, log)[0]["suggested"] == "Insufficient historical evidence"


def test_weekly_digest_section():
    from src import notify
    body = notify.build_digest([], benchmark={
        "pending": [{"applied": "2026-12-22", "company": "Acme", "title": "VP Energy",
                     "suggested": "Insufficient historical evidence", "why": "no stored record"}],
        "lost": [{"id": "acme-vp", "gate": "lost"}]})
    assert "Weekly check: applications" in body and "`acme-vp` (lost)" in body
    assert "VP Energy" in body
    assert "Weekly check: applications" not in notify.build_digest([], benchmark={"pending": [], "lost": []})


def test_weekly_never_raises(monkeypatch):
    monkeypatch.setattr(ab, "pending", lambda *a, **k: 1 / 0)
    assert ab.weekly(CONFIG, SEEN) is None


# ---- stable posting ids ------------------------------------------------------

def test_every_case_is_found_by_its_posting_id_whatever_its_title():
    """Employers retitle postings (Crusoe's 'Principal Hardware Product
    Manager - Spark' became 'Group Product Manager - Spark'; Tesla's req
    287350, Vantage's R24223): the benchmark finds each case by its posting
    id, never by its title."""
    if not SEEN:
        pytest.skip("no state")
    for c in DATA["cases"]:
        assert ab._ids(c.get("posting_url") or c["url"]) & set(c["posting_ids"]), c["id"]
        if c.get("record") in SEEN:   # records closed 180 days ago are pruned
            app = {"url": c.get("posting_url") or c["url"], "title": "Renamed by the employer",
                   "company": c["company"]}
            assert ab.find_record(app, SEEN) == c["record"], c["id"]


def test_ids_by_board():
    assert ab._ids("https://jobs.ashbyhq.com/crusoe/41edbcf8-0dfc-4bfc-a76d-881e421a64e4") == {
        "41edbcf8-0dfc-4bfc-a76d-881e421a64e4"}      # no digit runs read out of the UUID
    assert ab._ids("https://x.wd1.myworkdayjobs.com/en-US/A/job/USA-Remote/"
                   "Global-Product-Line-Manager----Modular_WD230494-3") == {"wd230494"}
    assert ab._ids("https://nextracker.wd5.myworkdayjobs.com/en-US/n/job/NJ/"
                   "Director--Product-Management--BESS_NX-5353") == {"nx5353"}
    assert ab._ids("https://www.tesla.com/careers/search/job/287350?source=Indeed") == {"287350"}


def test_a_retitled_posting_is_the_same_case():
    seen = {"r1": {"title": "Principal Hardware Product Manager - Spark", "company": "Crusoe",
                   "url": "https://jobs.ashbyhq.com/Crusoe/41edbcf8-0dfc-4bfc-a76d-881e421a64e4",
                   "first_seen": "2026-09-30"}}
    app = {"url": "https://jobs.ashbyhq.com/crusoe/41edbcf8-0dfc-4bfc-a76d-881e421a64e4",
           "title": "Group Product Manager - Spark", "company": "Crusoe"}
    assert ab.find_record(app, seen) == "r1"


def test_distinct_requisitions_with_one_title_stay_apart():
    """Intersect posted three 'Power Developer' roles; he applied to one."""
    lever = "https://jobs.lever.co/intersect/"
    seen = {k: {"title": "Power Developer", "company": "Intersect", "url": lever + u,
                "first_seen": d}
            for k, u, d in (("a", "fea82305-0000-4000-8000-000000000001", "2026-09-01"),
                            ("b", "13caf800-6fd1-4173-b492-82011baee049", "2026-10-04"),
                            ("c", "68bc1e17-91e0-42a1-a6c3-9494acb19d09", "2026-12-17"))}
    app = {"url": lever + "13caf800-6fd1-4173-b492-82011baee049",
           "title": "Power Developer", "company": "Intersect"}
    assert ab.find_record(app, seen) == "b"
    # An id no record carries is not matched by title.
    assert ab.find_record({**app, "url": lever + "00000000-0000-4000-8000-000000000000"}, seen) is None
    # Similar Workday titles, different requisitions.
    wd = "https://x.wd5.myworkdayjobs.com/en-US/s/job/CA/"
    seen = {"e": {"title": "DSX Energy Engineer", "company": "NVIDIA",
                  "url": wd + "DSX-Energy-Engineer_JR2028854", "first_seen": "2026-12-20"},
            "d": {"title": "DSX Delivery Energy Engineer", "company": "NVIDIA",
                  "url": wd + "DSX-Delivery-Energy-Engineer_JR2031272", "first_seen": "2026-12-20"}}
    assert ab.find_record({"url": wd + "x_JR2031272", "title": "DSX Energy Engineer",
                           "company": "NVIDIA"}, seen) == "d"


def test_one_posting_from_two_sources_is_its_earliest_record():
    seen = {"indeed": {"title": "Sr Principal PM, Energy Systems", "company": "Vantage",
                       "url": "https://www.indeed.com/viewjob?jk=446a0a96cfb1fb02",
                       "apply_url": "https://vantagedc.wd1.myworkdayjobs.com/x/job/D/Senior-Director_R24223",
                       "first_seen": "2026-12-06"},
            "workday": {"title": "Senior Director, Energy Systems", "company": "Vantage Data Centers",
                        "url": "https://vantagedc.wd1.myworkdayjobs.com/x/job/D/Senior-Director_R24223",
                        "first_seen": "2026-08-18"}}
    app = {"url": "https://vantagedc.wd1.myworkdayjobs.com/en-US/Vantage/job/D/S_R24223",
           "title": "x", "company": "Vantage"}
    assert ab.find_record(app, seen) == "workday"
