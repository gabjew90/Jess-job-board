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
