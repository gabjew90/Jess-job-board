"""Model-free tests for the title screen's bookkeeping and the code-side
scoring policy. The model call itself (screen.judge / triage.score) is
stubbed; what is under test is what the pipeline does with the verdicts.

Run: python -m pytest -q tests
"""
import json

import pytest

from src import screen, triage
from src.models import Job


def job(title="Director, Power Infrastructure", company="Acme", url=None):
    return Job(title=title, company=company, location="US",
               url=url or f"https://x/{title}", source="greenhouse",
               description="power infrastructure strategy")


CONFIG = {"title_exclusions": [], "priority_topics": [],
          "rescue_title_keywords": ["director"]}


def current_mark(j, config=None):
    """A remembered drop given under today's prompt, profile and model,
    which binds without being judged again."""
    return screen._mark(j, screen.verdict_version(config or CONFIG)).replace(
        screen._today(), "2099-01-01", 1)


@pytest.fixture
def memory(tmp_path, monkeypatch):
    """Isolate state/screened_out.json."""
    path = tmp_path / "screened_out.json"
    monkeypatch.setattr(screen, "FILE", path)
    return path


def test_remembered_drop_is_binding_on_later_runs(memory, monkeypatch):
    """The leak this fixes: the screen drops a keyword pass, remembers it,
    and on the next run it is skipped for re-judging but was still handed
    on for scoring."""
    j = job()
    monkeypatch.setattr(screen, "judge", lambda jobs: {j.job_id: False})
    kept, rejected, stats = screen.apply([j], [j], {}, CONFIG)
    assert kept == [] and [r.job_id for r in rejected] == [j.job_id]
    assert stats["dropped"] == 1 and stats["held"] == 0
    assert json.loads(memory.read_text()).get(j.job_id)

    # Run two: same posting, still passing the keyword filter. It must not
    # be re-judged (costly) and must not reach scoring (the bug).
    def no_rejudge(jobs):
        assert not jobs, "re-judged a remembered drop (a paid model call)"
        return {}
    monkeypatch.setattr(screen, "judge", no_rejudge)
    kept, rejected, stats = screen.apply([j], [j], {}, CONFIG)
    assert kept == []
    assert stats["held"] == 1


def test_remembered_drop_binds_even_when_the_screen_is_unavailable(memory, monkeypatch):
    j = job()
    screen.save({j.job_id: "2099-01-01"})
    monkeypatch.setattr(screen, "judge", lambda jobs: {})  # CLI down / all chunks failed
    kept, _, stats = screen.apply([j], [j], {}, CONFIG)
    assert kept == [] and stats["held"] == 1


def test_unremembered_posting_still_flows_through(memory, monkeypatch):
    j, other = job(), job(title="Director, Grid Strategy")
    screen.save({j.job_id: "2099-01-01"})
    monkeypatch.setattr(screen, "judge", lambda jobs: {other.job_id: True})
    kept, _, stats = screen.apply([j, other], [j, other], {}, CONFIG)
    assert [k.job_id for k in kept] == [other.job_id]
    assert stats["held"] == 1


def test_expired_memory_lets_a_posting_back_in(memory, monkeypatch):
    j = job()
    screen.save({j.job_id: "2000-01-01"})  # older than RETENTION_DAYS: pruned on save
    assert screen.load() == {}
    monkeypatch.setattr(screen, "judge", lambda jobs: {j.job_id: True})
    kept, _, stats = screen.apply([j], [j], {}, CONFIG)
    assert [k.job_id for k in kept] == [j.job_id] and stats["held"] == 0


def test_seniority_cap_is_applied_by_triage_not_the_caller():
    """The cap used to live in main.py, so the eval graded a band no record
    ever carried. finalize() is the single definition of the final band."""
    capped = triage.finalize({"band": "top", "score": 90, "seniority_match": False})
    assert capped["band"] == "weak" and capped["score"] == triage.BAND_SCORE["weak"]

    for band in ("misfit", "weak"):
        rec = {"band": band, "score": triage.BAND_SCORE[band], "seniority_match": False}
        assert triage.finalize(dict(rec)) == rec  # already at or below the cap

    passed = {"band": "top", "score": 90, "seniority_match": True}
    assert triage.finalize(dict(passed)) == passed


def test_score_returns_final_bands(monkeypatch):
    j = job()
    monkeypatch.setattr(triage, "available", lambda: True)
    monkeypatch.setattr(triage, "_score_chunk", lambda chunk, p, f: {
        j.job_id: {"band": "strong", "score": 75, "rationale": "", 
                   "seniority_match": False, "pay": "", "work_mode": ""}})
    out = triage.score([j], "")
    assert out[j.job_id]["band"] == "weak", "score() must return the band that ships"


def test_fingerprint_tracks_the_policy_not_just_the_rubric(monkeypatch):
    before = triage.scoring_fingerprint("fb")
    monkeypatch.setattr(triage, "POLICY_VERSION", triage.POLICY_VERSION + 1)
    after = triage.scoring_fingerprint("fb")
    assert before["rubric"] == after["rubric"]
    assert before["policy"] != after["policy"], "a policy change must change the fingerprint"


def test_screen_eval_cases_are_well_formed():
    data = json.loads(screen.Path("eval/screen_cases.json").read_text())["cases"]
    assert len({c["id"] for c in data}) == len(data), "duplicate case ids"
    for c in data:
        assert c["title"] and c["company"] and c["reason"]
        assert isinstance(c["expected_keep"], bool)
    # Starts empty for a fresh watcher; once cases exist the set must cover
    # both polarities, or the screen eval only ever proves one direction.
    if data:
        assert any(c["expected_keep"] for c in data), "no keep case"
        assert any(not c["expected_keep"] for c in data), "no drop case"


def test_target_employer_keyword_pass_is_never_dropped(memory, monkeypatch):
    """Anthropic's "Data Center Power Generation and Microgrids Engineer"
    passed the keyword filter, was dropped on its title, and the owner
    applied to it from elsewhere (2026-10-30)."""
    cfg = {**CONFIG, "target_employers": ["Anthropic"]}
    role = job("Data Center Power Generation and Microgrids Engineer", "Anthropic")
    other = job("Data Center Electrical Engineer", "Acme")
    monkeypatch.setattr(screen, "judge", lambda jobs: {j.job_id: False for j in jobs})
    kept, rejected, stats = screen.apply([role, other], [role, other], {}, cfg)
    assert [k.job_id for k in kept] == [role.job_id]
    assert [r.job_id for r in rejected] == [other.job_id]
    assert "Data Center Electrical Engineer @ Acme" in json.loads(memory.read_text())[other.job_id], \
        "a drop is remembered with its title, so it can be audited"


def test_a_remembered_drop_at_a_target_employer_no_longer_holds(memory, monkeypatch):
    role = job("Data Center Power Generation and Microgrids Engineer", "Anthropic")
    screen.save({role.job_id: "2099-01-01"})
    monkeypatch.setattr(screen, "judge", lambda jobs: {})
    kept, _, stats = screen.apply([role], [role], {}, {**CONFIG, "target_employers": ["Anthropic"]})
    assert [k.job_id for k in kept] == [role.job_id] and stats["held"] == 0


def test_pay_floor_caps_a_full_range_below_it_only():
    rec = lambda pay, band="strong", **kw: {"band": band, "score": 75, "pay": pay, **kw}  # noqa: E731
    low = rec("$113,000–$165,000/yr")
    assert triage.pay_cap(low, 170000) and low["band"] == "possible" and low["pay_capped"] == "strong"
    assert not triage.pay_cap(rec("$150,000–$180,000/yr"), 170000)
    assert not triage.pay_cap(rec("$162,700"), 170000), "a single figure is often the floor"
    assert not triage.pay_cap(rec("$45–$60/hr", "possible"), 170000)
    assert not triage.pay_cap(rec("$100,000–$120,000", scoring_fingerprint={"owner": "x"}), 170000)
    assert not triage.pay_cap(rec("$100,000–$120,000"), 0), "no floor configured"


def test_pay_parsing_reads_the_whole_range():
    from src.util import pay_max_yearly as top
    assert top("$150,000 - 190,000") == 190000 and top("$160-190K") == 190000
    assert top("USD $00,000 - 00,000/annum") is None
    assert top("$85K–$95K annually + daily per diem") == 95000


def test_a_capped_record_is_restored_when_the_floor_no_longer_applies():
    rec = {"band": "top", "score": 90, "pay": "$120,000–$150,000/yr"}
    assert triage.pay_cap(rec, 170000) and rec["band"] == "possible"
    assert not triage.pay_cap(rec, 0) and rec["band"] == "top" and "pay_capped" not in rec


def reply(*items):
    """Answers (number, keep[, title]); every test title here starts "Director"."""
    return json.dumps([{"job_id": i[0], "keep": i[1], "title": i[2] if len(i) > 2 else "Director"}
                       for i in items])


@pytest.fixture
def model(monkeypatch):
    """Scripted model replies; records the prompts."""
    prompts, replies = [], []

    def run(prompt, name):
        prompts.append(prompt)
        out = replies.pop(0)
        if isinstance(out, Exception):
            raise out
        return out
    monkeypatch.setattr(triage, "available", lambda: True)
    monkeypatch.setattr(triage, "_run_claude", run)
    return prompts, replies


def test_titles_a_reply_leaves_out_are_asked_about_again(model):
    prompts, replies = model
    a, b, c = job("Director A"), job("Director B"), job("Director C")
    replies += [reply((2, True)), reply((1, False), ("2", True))]   # keeps only, then the rest
    assert screen.judge([a, b, c]) == {b.job_id: True, a.job_id: False, c.job_id: True}
    assert "exactly 3 objects" in prompts[0] and "1 | Director A" in prompts[0]
    assert "exactly 2 objects" in prompts[1] and "2 | Director C" in prompts[1]


def test_malformed_verdicts_count_as_missing_and_are_logged(model, caplog):
    _, replies = model
    jobs = [job(f"Director {n}") for n in range(5)]
    bad = reply((1, True), (2, "false"), (3, None), (4, True), (4, False), (9, True))
    replies += [bad, reply((1, "false"))]
    assert screen.judge(jobs) == {jobs[0].job_id: True}
    assert "no verdict for 4 of 5 titles" in caplog.text


def test_an_answer_for_another_title_counts_as_missing(model):
    """The model skips line 2 and keeps counting: line 2 gets line 3's drop."""
    _, replies = model
    a, b, c = job("Director, Grid"), job("VP, Power"), job("Welder")
    replies += [reply((1, True, "Director, Grid"), (2, False, "Welder")),
                reply((1, True, "VP, Power"), (2, False, "Welder"))]
    assert screen.judge([a, b, c]) == {a.job_id: True, b.job_id: True, c.job_id: False}


def test_a_failed_call_is_not_repeated_but_an_unreadable_reply_is(model, monkeypatch):
    prompts, replies = model
    monkeypatch.setattr(screen, "CHUNK", 1)
    a, b = job("Director A"), job("Director B")
    replies += [RuntimeError("timed out"), "[cut off", reply((1, True))]
    assert screen.judge([a, b]) == {b.job_id: True}
    assert len(prompts) == 3 and "Director B" in prompts[2]


def test_a_workday_description_does_not_exempt_a_target_role_from_the_screen(memory, monkeypatch):
    cfg = {**CONFIG, "target_employers": ["Acme"], "title_keywords": ["power"],
           "description_keywords": ["energy storage"]}
    legal, power = job("Director, Legal"), job("Power Director")
    for j in (legal, power):
        j.source, j.description = "workday", "We build energy storage"
    monkeypatch.setattr(screen, "judge", lambda jobs: {j.job_id: False for j in jobs})
    kept, rejected, _ = screen.apply([legal, power], [legal, power], {}, cfg)
    assert kept == [power] and rejected == [legal]


def test_only_titles_whose_verdict_matters_are_judged_passes_first(memory, monkeypatch):
    cfg = {**CONFIG, "target_employers": ["Anthropic"]}
    hopeless, rescue = job("Accountant"), job("Director, Platforms")
    passes, target = job("Grid Engineer"), job("Power Engineer", "Anthropic")
    asked = []
    monkeypatch.setattr(screen, "judge", lambda jobs: asked.extend(jobs) or {j.job_id: True for j in jobs})
    kept, rejected, stats = screen.apply([hopeless, rescue, passes, target], [passes, target], {}, cfg)
    assert asked == [passes, rescue]
    assert {j.job_id for j in kept} == {passes.job_id, target.job_id, rescue.job_id}
    assert rejected == [hopeless] and stats["rescued"] == 1
    assert hopeless.job_id not in screen.load()


def nebius(location, **rec):
    """A posting on the employer's board, and the record stored for it
    under another location (so another job id)."""
    url = "https://job-boards.greenhouse.io/nebius/jobs/4937231101"
    stored = Job(title="Due Diligence Manager", company="Nebius", location="Remote - Europe",
                 url=url, source="greenhouse", description="")
    now = Job(title="Due Diligence Manager", company="Nebius", location=location,
              url=url, source="greenhouse", description="")
    record = {"title": stored.title, "company": "Nebius", "location": stored.location,
              "url": url, "source": "greenhouse", "band": "strong", "score": 75,
              "first_seen": "2026-12-11", **rec}
    return now, {stored.job_id: record}


def no_judging(jobs):
    assert not jobs, "judged a tracked posting (a paid model call)"
    return {}


@pytest.mark.parametrize("passes_keywords", [True, False])
def test_a_remembered_drop_does_not_stop_a_closed_role_reopening(memory, monkeypatch, passes_keywords):
    from src import state
    j, seen = nebius("Singapore", active=False, closed="2026-12-15")
    screen.save({j.job_id: "2099-01-01"})
    monkeypatch.setattr(screen, "judge", no_judging)
    kept, _, stats = screen.apply([j], [j] if passes_keywords else [], seen, CONFIG)
    assert [k.job_id for k in kept] == [j.job_id] and stats["held"] == 0
    assert state.split_new(kept, seen) == []          # not new, so never scored again
    (rec,) = seen.values()
    assert rec["active"] and rec["reopened"] and rec["band"] == "strong"


def test_a_tracked_posting_under_a_new_location_is_not_judged_again(memory, monkeypatch):
    j, seen = nebius("Singapore")
    monkeypatch.setattr(screen, "judge", no_judging)
    kept, _, _ = screen.apply([j], [j], seen, CONFIG)
    assert [k.job_id for k in kept] == [j.job_id] and screen.load() == {}


def test_a_dropped_posting_never_takes_over_an_open_roles_link(memory, monkeypatch):
    from dataclasses import replace
    from src import state
    j, seen = nebius("Singapore")
    other = replace(j, url="https://job-boards.greenhouse.io/nebius/jobs/5999999101")
    screen.save({other.job_id: current_mark(other)})
    monkeypatch.setattr(screen, "judge", no_judging)
    kept, _, stats = screen.apply([other], [other], seen, CONFIG)
    assert kept == [] and stats["held"] == 1


def test_a_copy_of_a_hidden_role_is_neither_judged_nor_passed_on(memory, monkeypatch):
    j, seen = nebius("Singapore", active=False, closed="2026-12-01", hidden=True)
    monkeypatch.setattr(screen, "judge", no_judging)
    kept, _, _ = screen.apply([j], [j], seen, CONFIG)
    assert kept == []


def test_a_remembered_drop_holds_a_relisting_of_a_role_the_owner_closed(memory, monkeypatch):
    j, seen = nebius("Singapore", active=False, closed="2026-12-01", owner_closed=True)
    screen.save({j.job_id: current_mark(j)})
    monkeypatch.setattr(screen, "judge", no_judging)
    kept, _, stats = screen.apply([j], [j], seen, CONFIG)
    assert kept == [] and stats["held"] == 1


def test_the_owners_verdicts_are_applied_before_the_title_screen():
    """The screen reads `owner_closed` and `hidden`, so a verdict filed since
    the last run must already be on the record. (Read as text: importing
    src.main needs packages the test job does not install.)"""
    from pathlib import Path
    main = Path("src/main.py").read_text(encoding="utf-8")
    assert (main.index("feedback.sweep_state(") < main.index("feedback.apply_verdicts(")
            < main.index("screen.apply(") < main.index("expiry.sweep(") < main.index("split_new("))


# ---- versioned verdicts -------------------------------------------------

def test_a_drop_records_the_regime_it_was_given_under(memory, monkeypatch):
    j = job()
    monkeypatch.setattr(screen, "judge", lambda jobs: {j.job_id: False})
    screen.apply([j], [j], {}, CONFIG)
    mark = screen.load()[j.job_id]
    assert screen.current(mark, screen.verdict_version(CONFIG))
    assert mark.split(" | ")[0] == screen._today()      # retention still reads a date


def test_a_prompt_or_profile_change_makes_verdicts_stale(monkeypatch):
    v = screen.verdict_version(CONFIG)
    monkeypatch.setattr(screen, "PROMPT", screen.PROMPT + " ")
    assert screen.verdict_version(CONFIG) != v
    assert not screen.current("2026-11-03", v)                       # before versioning
    assert not screen.current("2026-12-18 | Title @ Co", v)
    assert not screen.current("2026-12-18 | v:00000000 | Title @ Co", v)


def test_a_stale_drop_is_judged_again_and_reversed(memory, monkeypatch):
    """NVIDIA's "DSX Energy Engineer", dropped 2026-11-03, stayed hidden 47
    days under prompts that had since changed."""
    j = job()
    screen.save({j.job_id: "2099-01-01 | Director, Power Infrastructure @ Acme"})
    asked = []
    monkeypatch.setattr(screen, "judge", lambda jobs: asked.extend(jobs) or {j.job_id: True})
    kept, _, stats = screen.apply([j], [j], {}, CONFIG)
    assert [k.job_id for k in kept] == [j.job_id] and asked == [j]
    assert stats["restored"] == 1 and stats["rescued"] == 0 and stats["stale"] == 1
    assert j.job_id not in screen.load()


def test_a_stale_drop_upheld_is_rewritten_under_the_current_regime(memory, monkeypatch):
    j = job()
    screen.save({j.job_id: "2099-01-01"})
    monkeypatch.setattr(screen, "judge", lambda jobs: {j.job_id: False})
    kept, _, stats = screen.apply([j], [j], {}, CONFIG)
    assert kept == [] and stats["rejudged"] == 1 and stats["restored"] == 0
    assert screen.current(screen.load()[j.job_id], screen.verdict_version(CONFIG))


def test_stale_keyword_rejects_with_a_rescue_signal_are_judged_again(memory, monkeypatch):
    j = job("Director, Strategy")        # not a keyword pass: kept list is empty
    screen.save({j.job_id: "2099-01-01"})
    monkeypatch.setattr(screen, "judge", lambda jobs: {x.job_id: True for x in jobs})
    kept, _, stats = screen.apply([j], [], {}, CONFIG)
    assert [k.job_id for k in kept] == [j.job_id] and stats["restored"] == 1


def test_rejudging_is_capped_per_run_target_employers_first(memory, monkeypatch):
    """A regime change must not re-judge the whole memory at once."""
    passes = [job(f"Director, Power {n}") for n in range(5)]
    reject = job("Director, Grid", "Target Co")     # a keyword reject at a target employer
    jobs = passes + [reject]
    screen.save({j.job_id: "2099-01-01" for j in jobs})
    asked = []
    monkeypatch.setattr(screen, "judge", lambda js: asked.extend(js) or {})
    cfg = {**CONFIG, "screen_rejudge_per_run": 2, "target_employers": ["Target Co"]}
    _, _, stats = screen.apply(jobs, list(passes), {}, cfg)
    assert len(asked) == 2 and asked[0].company == "Target Co" and stats["stale"] == 6
    asked.clear()
    screen.apply(jobs, list(passes), {}, {**cfg, "screen_rejudge_per_run": 0})
    assert asked == []


def test_current_drops_are_not_judged_again(memory, monkeypatch):
    j = job()
    screen.save({j.job_id: current_mark(j)})
    monkeypatch.setattr(screen, "judge", lambda jobs: jobs and pytest.fail("re-judged a current verdict") or {})
    kept, _, stats = screen.apply([j], [j], {}, CONFIG)
    assert kept == [] and stats["held"] == 1 and stats["stale"] == 0


# ---- Tier 1 ---------------------------------------------------------------

TIER1 = {**CONFIG, "tier1_employers": ["Crusoe"], "tier1_permissive": True,
         "title_keywords": ["power"], "description_keywords": []}


def test_tier1_is_off_unless_switched_on():
    assert screen._tier1({**TIER1, "tier1_permissive": False}) == set()
    assert screen._tier1(TIER1) == {"crusoe"}


def test_tier1_keyword_pass_skips_the_screen_and_a_remembered_drop(memory, monkeypatch):
    j = job("Power Systems Lead", "Crusoe")
    screen.save({j.job_id: current_mark(j, TIER1)})
    monkeypatch.setattr(screen, "judge", lambda jobs: jobs and pytest.fail("judged a Tier 1 pass") or {})
    kept, _, stats = screen.apply([j], [j], {}, TIER1)
    assert [k.job_id for k in kept] == [j.job_id] and stats["held"] == 0


def test_tier1_keyword_reject_with_a_role_signal_goes_to_the_scorer(memory, monkeypatch):
    """Crusoe's "Group Product Manager - Spark" (applied 2026-10-01) has no
    domain word in its title."""
    j = job("Group Product Manager - Spark", "Crusoe")
    cfg = {**TIER1, "rescue_title_keywords": ["product manager"]}
    monkeypatch.setattr(screen, "judge", lambda jobs: jobs and pytest.fail("judged") or {})
    kept, _, stats = screen.apply([j], [], {}, cfg)
    assert [k.job_id for k in kept] == [j.job_id] and stats["tier1_promoted"] == 1
    off = {**cfg, "tier1_permissive": False}
    asked = []
    monkeypatch.setattr(screen, "judge", lambda jobs: asked.extend(jobs) or {})
    kept, _, _ = screen.apply([j], [], {}, off)
    assert kept == [] and asked == [j]           # off: the screen decides, as before


def test_tier1_other_keyword_rejects_are_judged_leniently(memory, monkeypatch):
    j = job("Spark Platform Owner", "Crusoe")
    other = job("Spark Platform Owner", "Elsewhere")
    prompts = []
    monkeypatch.setattr(screen.triage, "available", lambda: True)
    monkeypatch.setattr(screen.triage, "_run_claude",
                        lambda prompt, model: prompts.append(prompt) or '[{"job_id": 1, "title": "Spark Platform Owner", "keep": true}]')
    kept, _, stats = screen.apply([j, other], [], {}, TIER1)
    assert [k.job_id for k in kept] == [j.job_id] and stats["tier1_judged"] == 1
    assert "| TIER 1" in prompts[0] and screen.TIER1_NOTE in prompts[0]
    # The other employer's title has no rescue signal: never asked about.
    assert "Elsewhere" not in prompts[0]


def test_tier1_promotions_are_capped(memory, monkeypatch):
    jobs = [job(f"Director, Spark {n}", "Crusoe") for n in range(4)]
    monkeypatch.setattr(screen, "judge", lambda js: {})
    kept, _, stats = screen.apply(jobs, [], {}, {**TIER1, "tier1_promoted_per_run": 3})
    assert stats["tier1_promoted"] == 3 and len(kept) == 3


def test_turning_tier1_on_changes_the_verdict_regime():
    assert screen.verdict_version(TIER1) != screen.verdict_version({**TIER1, "tier1_permissive": False})


def test_a_tier1_promotion_is_not_also_judged_again(memory, monkeypatch):
    """A stale remembered drop that Tier 1 promotes goes to the scorer
    unjudged; it must not be re-judged and dropped in the same run."""
    # A keyword pass owed only to title_terms, with a role signal but no
    # senior title: not shielded, so a remembered drop holds it.
    j = job("Program Manager, Spark", "Crusoe")
    screen.save({j.job_id: "2099-01-01"})            # stale
    cfg = {**TIER1, "title_terms": ["spark"],
           "rescue_title_keywords": ["director", "program manager"]}
    monkeypatch.setattr(screen, "judge", lambda jobs: {x.job_id: False for x in jobs})
    kept, _, stats = screen.apply([j], [j], {}, cfg)
    assert [k.job_id for k in kept] == [j.job_id] and stats["rejudged"] == 0


def test_every_remembered_drop_is_archived_as_one(memory, monkeypatch):
    reject = job("Director, Strategy")               # keyword reject, rescue signal
    screen.save({reject.job_id: current_mark(reject)})
    monkeypatch.setattr(screen, "judge", lambda jobs: {})
    screen.apply([reject], [], {}, CONFIG)
    assert screen.DECISIONS == {reject.job_id: "remembered_drop"}
