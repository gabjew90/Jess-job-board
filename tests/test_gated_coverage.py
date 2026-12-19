"""The Dec 2026 coverage changes in the shared src/ are switched on by
config keys that only Job-watcher sets (title_terms, description_terms,
leadership_title_pattern, stretch_roles). This board sets none of them, so
its filter, screen and scoring behave as before.

Run: python -m pytest -q tests
"""
import json
from pathlib import Path

from src import filters, screen, triage
from src.models import Job

LIVE = json.loads(Path("config.json").read_text())


def test_this_board_sets_none_of_the_gated_keys():
    for key in ("title_terms", "description_terms", "leadership_title_pattern", "stretch_roles"):
        assert key not in LIVE, f"{key} would carry Job-watcher's preferences here"


def test_no_title_is_protected_and_rescue_is_the_keyword_list():
    j = Job(title="Global Product Line Manager - Modular", company="Flex", location="US",
            url="https://x", source="workday", description="")
    assert not filters.leadership_title(j.title, LIVE)
    assert not screen.protected(j, LIVE)
    assert filters.rescue_signal("Director, Development", LIVE)


def test_scoring_keeps_the_default_seniority_rule():
    assert triage.STRETCH is False
    assert triage._seniority() == triage.SENIORITY_DEFAULT
