"""The per-run archive (src/run_archive.py)."""
from src import run_archive, screen
from src.models import Job

CONFIG = {"title_exclusions": ["technician"], "priority_topics": [],
          "rescue_title_keywords": ["director"]}


def job(title, desc=""):
    return Job(title=title, company="Acme", location="US", url=f"https://x/{title}",
               source="greenhouse", description=desc)


def test_every_posting_gets_one_decision_and_its_description(tmp_path):
    new, tracked, rejected, excluded, dropped = (
        job("Director, Power", "d" * 9000), job("Energy Lead"), job("Accountant"),
        job("Field Technician"), job("Power Engineer"))
    raw = [new, tracked, rejected, excluded, dropped, new]          # a duplicate
    path = tmp_path / "a.jsonl.gz"
    counts = run_archive.write(
        raw, {dropped.job_id: "screen_drop"},
        keyword_ids={new.job_id, tracked.job_id, dropped.job_id},
        kept_ids={new.job_id, tracked.job_id}, new_ids={new.job_id},
        config=CONFIG, path=path)
    rows = {r["title"]: r for r in run_archive.read(path)}
    assert len(rows) == 5
    assert {t: r["decision"] for t, r in rows.items()} == {
        "Director, Power": "new", "Energy Lead": "tracked", "Accountant": "keyword_reject",
        "Field Technician": "excluded", "Power Engineer": "screen_drop"}
    assert rows["Director, Power"]["description_len"] == 9000
    assert len(rows["Director, Power"]["description"]) == run_archive.DESCRIPTION_CAP
    assert rows["Accountant"]["keyword"] == "reject" and counts["new"] == 1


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


def test_main_writes_the_archive_after_split_new():
    main = open("src/main.py").read()
    assert main.index("split_new(") < main.index("run_archive.write(")
