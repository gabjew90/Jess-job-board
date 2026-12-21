"""The per-run archive (src/run_archive.py)."""
import json

from src import run_archive, screen
from src.models import Job

CONFIG = {"title_exclusions": ["technician"], "priority_topics": [],
          "rescue_title_keywords": ["director"]}


def job(title, desc=""):
    return Job(title=title, company="Acme", location="US", url=f"https://x/{title}",
               source="greenhouse", description=desc)


def test_every_posting_gets_a_path_an_outcome_and_its_description(tmp_path):
    new, tracked, rejected, excluded, dropped = (
        job("Director, Power", "d" * 9000), job("Energy Lead"), job("Accountant"),
        job("Field Technician"), job("Power Engineer"))
    raw = [new, tracked, rejected, excluded, dropped, new]          # a duplicate
    path = tmp_path / "a.jsonl.gz"
    counts = run_archive.write(
        raw, {dropped.job_id: "screen_drop", new.job_id: "rescued",
              tracked.job_id: "tracked"},
        keyword_ids={tracked.job_id, dropped.job_id},
        kept_ids={new.job_id, tracked.job_id}, new_ids={new.job_id},
        config=CONFIG, path=path)
    rows = {r["title"]: r for r in run_archive.read(path)}
    assert len(rows) == 5
    assert {t: (r["path"], r["outcome"]) for t, r in rows.items()} == {
        "Director, Power": ("rescued", "new"), "Energy Lead": ("tracked", "tracked"),
        "Accountant": ("keyword_reject", "turned_away"),
        "Field Technician": ("excluded", "turned_away"),
        "Power Engineer": ("screen_drop", "turned_away")}
    assert rows["Director, Power"]["description_len"] == 9000
    assert len(rows["Director, Power"]["description"]) == run_archive.DESCRIPTION_CAP
    assert rows["Accountant"]["keyword"] == "reject" and counts["outcome"]["new"] == 1


def test_a_posting_re_keyed_by_split_new_keeps_its_path(tmp_path):
    j = job("Director, Power")
    gate_id, gate_ids = j.job_id, {id(j): j.job_id}
    j.key = "another-opening"
    path = tmp_path / "a.jsonl.gz"
    run_archive.write([j], {gate_id: "restored"}, {gate_id}, {j.job_id}, {j.job_id},
                      CONFIG, gate_ids, path=path)
    (row,) = run_archive.read(path)
    assert (row["job_id"], row["keyword"], row["path"], row["outcome"]) == (
        "another-opening", "pass", "restored", "new")


def test_bands_are_added_after_scoring_and_only_to_stored_postings(tmp_path):
    new, away = job("Director, Power"), job("Accountant")
    path = tmp_path / "a.jsonl.gz"
    run_archive.write([new, away], {}, set(), {new.job_id}, {new.job_id}, CONFIG, path=path)
    assert {r["band"] for r in run_archive.read(path)} == {None}
    run_archive.add_bands({new.job_id: {"band": "top", "score": 90},
                           away.job_id: {"band": "weak", "score": 30}}, path)
    assert {r["title"]: (r["band"], r["score"]) for r in run_archive.read(path)} == {
        "Director, Power": ("top", 90), "Accountant": (None, None)}
    run_archive.add_bands({}, tmp_path / "missing.gz")   # never fails the run


def test_a_merged_posting_carries_the_band_of_the_record_it_joined(tmp_path):
    from src import state
    at = lambda place: Job(title="Director, Power", company="Acme", location=place, source="greenhouse",
                           url="https://boards.greenhouse.io/acme/jobs/5551234")
    first, again = at("Austin, TX"), at("Dallas, TX")
    seen, merged = {}, {}
    state.split_new([first], seen)
    seen[first.job_id].update(band="top", score=91)
    assert state.split_new([again], seen, merged) == [] and merged == {again.job_id: first.job_id}
    path = tmp_path / "a.jsonl.gz"
    run_archive.write([again], {again.job_id: "rescued"}, set(), {again.job_id}, set(), CONFIG,
                      merged=merged, path=path)
    run_archive.add_bands(seen, path)
    (row,) = run_archive.read(path)
    assert (row["path"], row["outcome"], row["band"], row["score"]) == ("rescued", "tracked", "top", 91)


def test_the_description_survives_a_copy_without_one(tmp_path):
    path = tmp_path / "a.jsonl.gz"
    run_archive.write([job("Director, Power", "data center power"), job("Director, Power")],
                      {}, set(), set(), set(), CONFIG, path=path)
    (row,) = run_archive.read(path)
    assert row["description"] == "data center power" and row["description_len"] == 17


def test_a_rescue_candidate_without_a_verdict_is_not_a_keyword_reject(tmp_path, monkeypatch):
    monkeypatch.setattr(screen, "FILE", tmp_path / "s.json")
    monkeypatch.setattr(screen, "judge", lambda js: {})
    j = job("Director, Widgets")
    screen.apply([j], [], {}, {**CONFIG, "title_exclusions": []})
    assert screen.DECISIONS == {j.job_id: "rescue_unjudged"}


def test_a_broken_character_does_not_cost_the_archive(tmp_path):
    path = tmp_path / "a.jsonl.gz"
    run_archive.write([job("Director, Power", "cut emoji \ud83d"), job("Accountant")],
                      {}, set(), set(), set(), CONFIG, path=path)
    assert len(run_archive.read(path)) == 2


def test_a_failure_never_fails_the_run(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("")
    assert run_archive.write([job("X")], {}, set(), set(), set(), CONFIG,
                             path=blocked / "a.jsonl.gz") == {}


def test_screen_records_its_decisions(tmp_path, monkeypatch):
    monkeypatch.setattr(screen, "FILE", tmp_path / "s.json")
    drop, keep, flat = job("Power Technician Lead"), job("Director, Strategy"), job("Barista")
    monkeypatch.setattr(screen, "judge", lambda js: {drop.job_id: False, keep.job_id: True})
    screen.apply([drop, keep, flat], [drop], {}, {**CONFIG, "title_exclusions": []})
    assert screen.DECISIONS == {drop.job_id: "screen_drop", keep.job_id: "rescued",
                                flat.job_id: "passed_over"}


def test_screen_records_the_path_of_every_keyword_pass(tmp_path, monkeypatch):
    f = tmp_path / "s.json"
    monkeypatch.setattr(screen, "FILE", f)
    cfg = {**CONFIG, "title_exclusions": [], "target_employers": ["Target Co"]}
    at = lambda title, co="Acme": Job(title=title, company=co, location="US",
                                      url=f"https://x/{co}/{title}", source="greenhouse")
    kept, left, target, tier1, flat, back, upheld = (
        at("Director, Kept"), at("Director, No verdict"), at("Director, Power", "Target Co"),
        at("Director, Power", "First Co"), at("Barista", "First Co"),
        at("Director, Back"), at("Director, Upheld"))
    f.write_text(json.dumps({j.job_id: "2026-12-20 | old verdict" for j in (back, upheld)}))
    monkeypatch.setattr(screen, "judge", lambda js: {
        kept.job_id: True, flat.job_id: True, back.job_id: True, upheld.job_id: False})
    raw = [kept, left, target, tier1, flat, back, upheld]
    passes = [kept, left, target, tier1]
    paths = lambda: {j.title + " @ " + j.company: screen.DECISIONS[j.job_id] for j in raw}
    screen.apply(raw, passes, {}, {**cfg, "tier1_employers": ["First Co"], "tier1_permissive": True})
    assert paths() == {
        "Director, Kept @ Acme": "passed_screen", "Director, No verdict @ Acme": "unjudged",
        "Director, Power @ Target Co": "shielded", "Director, Power @ First Co": "tier1_shielded",
        "Barista @ First Co": "tier1_rescued", "Director, Back @ Acme": "restored",
        "Director, Upheld @ Acme": "dropped_again"}
    assert screen._tier1_ids == {tier1.job_id, flat.job_id}
    (row,) = run_archive.rows([flat], screen.DECISIONS, set(), set(), set(), cfg, "now",
                              tier1_ids=screen._tier1_ids)
    assert row["tier1"] is True
    screen.apply(raw, passes, {}, {**cfg, "tier1_employers": ["First Co"], "tier1_permissive": False})
    assert screen._tier1_ids == set()


def test_main_writes_the_archive_after_split_new():
    main = open("src/main.py").read()
    assert (main.index("gate_ids = {") < main.index("split_new(") < main.index("run_archive.write(")
            < main.index("triage.score(") < main.index("run_archive.add_bands("))
