"""The Workday cache: fetched off GitHub's network, read by the daily run."""
from datetime import datetime, timedelta, timezone

import pytest
import requests

from src import expiry, health, workday_cache
from src.models import Job
from src.sources import workday

URL = "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/US-Remote/PM_R1"
JOB = {"title": "Product Manager", "company": "Acme", "location": "Remote", "url": URL,
       "source": "workday", "date_posted": "2026-11-27", "job_id": "ignored"}


class Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code}")


def cache(age_hours=1, **over):
    at = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    return {"fetched_at": at.isoformat(timespec="seconds"), "jobs": [JOB],
            "boards": {"workday:acme": {"ok": True, "count": 1, "error": None},
                       "workday:down": {"ok": False, "count": 0, "error": "429"}},
            "alive": {URL: False}, **over}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(health, "_current", {})
    monkeypatch.setattr(workday, "_cache", {})
    monkeypatch.setattr(workday, "fetch_direct", lambda config: ["direct"])


CONFIG = {"workday_cache_url": "https://x/cache.json",
          "workday_boards": [{"tenant": "acme", "host": "acme.wd1.myworkdayjobs.com"},
                             {"tenant": "down", "host": "down.wd1.myworkdayjobs.com"}]}


def serve(monkeypatch, body, status=200):
    monkeypatch.setattr(workday.requests, "get", lambda url, **kw: Resp(body, status))


def test_no_cache_configured_fetches_directly():
    assert workday.fetch({}) == ["direct"]
    assert "workday-cache" not in health._current


def test_fresh_cache_supplies_postings_and_board_health(monkeypatch):
    serve(monkeypatch, cache())
    jobs = workday.fetch(CONFIG)
    assert [(j.title, j.url, j.date_posted) for j in jobs] == [("Product Manager", URL, "2026-11-27")]
    assert health._current["workday:acme"] == {"ok": True, "count": 1, "error": None, "tried": 1, "failed": 0}
    assert health._current["workday:down"]["ok"] is False
    assert health._current["workday-cache"]["ok"] is True


@pytest.mark.parametrize("body,status", [
    (cache(age_hours=workday.CACHE_MAX_AGE_HOURS + 1), 200),   # stale
    ({"fetched_at": "2026-11-28T00:00:00+00:00"}, 200),         # malformed
    (cache(jobs="oops"), 200),
    (cache(jobs=[{"title": "no other fields"}]), 200),
    (cache(alive=None), 200),
    (cache(boards={"workday:acme": "ok"}), 200),
    (cache(boards={"workday:acme": {"ok": True, "count": "n/a"}}), 200),
    (cache(jobs=[{**JOB, "title": None}]), 200),
    (cache(age_hours=-5), 200),                                 # dated in the future
    ({}, 404),
])
def test_unusable_cache_falls_back_and_is_recorded(monkeypatch, body, status):
    serve(monkeypatch, body, status)
    assert workday.fetch(CONFIG) == ["direct"]
    assert health._current["workday-cache"]["ok"] is False
    assert workday.cached_alive(URL) is None


def test_liveness_probe_answers_from_the_cache(monkeypatch):
    serve(monkeypatch, cache())
    workday.fetch(CONFIG)
    monkeypatch.setattr(expiry, "workday_request",
                        lambda *a, **kw: pytest.fail("asked Workday despite a cached verdict"))
    assert expiry._workday_alive(URL) is False


def test_with_a_cache_loaded_a_url_it_lacks_is_not_asked_of_workday(monkeypatch):
    serve(monkeypatch, cache())
    workday.fetch(CONFIG)
    monkeypatch.setattr(expiry, "workday_request",
                        lambda *a, **kw: pytest.fail("asked Workday from the refused network"))
    assert expiry._workday_alive(URL.replace("PM_R1", "PM_R2")) is None


def test_without_a_cache_the_probe_asks_workday(monkeypatch):
    monkeypatch.setattr(expiry, "workday_request", lambda *a, **kw: Resp({}, 200))
    assert expiry._workday_alive(URL) is True


def test_a_removed_boards_cached_postings_and_health_are_left_out(monkeypatch):
    gone = {**JOB, "title": "Old", "url": "https://gone.wd1.myworkdayjobs.com/en-US/C/job/X/Old_R9"}
    body = cache(jobs=[JOB, gone])
    body["boards"]["workday:gone"] = {"ok": True, "count": 1, "error": None}
    serve(monkeypatch, body)
    assert [j.title for j in workday.fetch(CONFIG)] == ["Product Manager"]
    assert "workday:gone" not in health._current


def test_a_cache_that_missed_a_day_is_used_and_flagged(monkeypatch):
    serve(monkeypatch, cache(age_hours=24.5))   # last night's, in a run started by tonight's failed fetch
    assert len(workday.fetch(CONFIG)) == 1
    entry = health._current["workday-cache"]
    assert entry["ok"] is False and "did not publish" in entry["error"] and entry["count"] == 1


def test_probe_urls_cover_open_workday_records_and_indeed_apply_links():
    apply = "https://acme.wd1.myworkdayjobs.com/Careers/job/US/Eng_R9?source=Indeed"
    seen = {
        "a": {"source": "workday", "url": URL},
        "b": {"source": "workday", "url": URL.replace("R1", "R2"), "active": False},
        "c": {"source": "indeed", "url": "https://indeed.com/viewjob?jk=1",
              "apply_url": apply, "apply_url_own": True},
        "d": {"source": "indeed", "url": "https://indeed.com/viewjob?jk=2", "apply_url": apply},
        "e": {"source": "greenhouse", "url": "https://boards.greenhouse.io/x/jobs/1"},
    }
    assert workday_cache.probe_urls(seen) == [URL, expiry._workday_job_url(apply)]


def test_probe_keeps_only_definite_answers(monkeypatch):
    monkeypatch.setattr(workday_cache, "PROBE_GAP", 0)
    verdicts = {"https://a.wd1.myworkdayjobs.com/1": True, "https://a.wd1.myworkdayjobs.com/2": None,
                "https://b.wd1.myworkdayjobs.com/1": False}
    monkeypatch.setattr(expiry, "_workday_alive", lambda url: verdicts[url])
    assert workday_cache.probe(list(verdicts)) == {
        "https://a.wd1.myworkdayjobs.com/1": True, "https://b.wd1.myworkdayjobs.com/1": False}


def test_a_configured_board_the_cache_lacks_is_recorded_as_failed(monkeypatch):
    serve(monkeypatch, cache())
    workday.fetch({**CONFIG, "workday_boards": CONFIG["workday_boards"]
                   + [{"tenant": "newco", "host": "newco.wd1.myworkdayjobs.com"}]})
    assert health._current["workday:newco"]["ok"] is False
    assert health._current["workday:acme"]["ok"] is True


def test_a_refused_fetch_writes_nothing(monkeypatch):
    def refused(config):
        health.record("workday:a", ok=False, error="429")
        health.record("workday:b", ok=False, error="429")
        health.record("workday:c", ok=True, count=3)
        return []
    monkeypatch.setattr(workday_cache, "_raw", lambda repo, path: {})
    monkeypatch.setattr(workday, "fetch_direct", refused)
    with pytest.raises(RuntimeError, match="1 of 3 boards"):
        workday_cache.build("owner/repo")


def test_publish_commits_to_the_cache_branch_and_leaves_the_checkout_alone(tmp_path, monkeypatch):
    import subprocess

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    git("init", "-q", "--bare", str(origin), cwd=tmp_path)
    git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    git("config", "user.email", "t@example.com", cwd=clone)
    git("config", "user.name", "t", cwd=clone)
    (clone / "code.py").write_text("x = 1\n")
    git("add", ".", cwd=clone)
    git("commit", "-qm", "code", cwd=clone)
    (clone / "code.py").write_text("x = 2  # uncommitted\n")
    monkeypatch.chdir(clone)
    out = tmp_path / "out"
    out.mkdir()
    for day in ("one", "two"):                 # the first publish creates the branch
        (out / "Job-watcher.json").write_text(day)
        workday_cache.publish([out / "Job-watcher.json"])
        assert git("show", "workday-cache:workday_cache/Job-watcher.json", cwd=origin) == day
    assert git("ls-tree", "-r", "--name-only", "workday-cache", cwd=origin).split() == ["workday_cache/Job-watcher.json"]
    assert git("rev-list", "--count", "workday-cache", cwd=origin).strip() == "2"
    assert (clone / "code.py").read_text() == "x = 2  # uncommitted\n"
    assert git("worktree", "list", cwd=clone).count("\n") == 1
    assert "workday-cache" not in git("branch", cwd=clone)


def test_a_git_failure_other_than_a_missing_branch_stops_the_publish(tmp_path, monkeypatch):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)                       # no origin: ls-remote fails with 128, not 2
    f = tmp_path / "Job-watcher.json"
    f.write_text("x")
    with pytest.raises(subprocess.CalledProcessError):
        workday_cache.publish([f])


def test_two_sites_of_one_tenant_keep_their_own_cache_health(monkeypatch):
    boards = [{"tenant": "acme", "host": "acme.wd1.myworkdayjobs.com", "site": "Careers"},
              {"tenant": "acme", "host": "acme.wd1.myworkdayjobs.com", "site": "Second", "label": "acme-second"}]
    serve(monkeypatch, cache(boards={"workday:acme": {"ok": True, "count": 1, "error": None},
                                     "workday:acme-second": {"ok": False, "count": 0, "error": "503"}}))
    workday.fetch({**CONFIG, "workday_boards": boards})
    assert health._current["workday:acme"]["ok"] is True
    assert health._current["workday:acme-second"] == {"ok": False, "count": 0, "error": "503", "tried": 1, "failed": 1}
    serve(monkeypatch, cache())   # a cache built before the second site was added
    monkeypatch.setattr(health, "_current", {})
    workday.fetch({**CONFIG, "workday_boards": boards})
    assert health._current["workday:acme-second"]["error"] == "not in the Workday cache"


RULES = {"title_keywords": ["energy"], "description_keywords": [], "title_exclusions": ["intern"],
         "priority_topics": [], "rescue_title_keywords": ["director"], "target_employers": ["Target"]}


def job(title, company="Acme", n=1, host="acme"):
    return Job(title=title, company=company, location="Remote", source="workday",
               url=f"https://{host}.wd1.myworkdayjobs.com/en-US/Careers/job/US/X_R{n}000")


def test_unscored_lists_what_the_daily_run_may_score():
    rescue, passes = job("Director, Platforms", n=1), job("Energy Manager", n=2)
    tracked, twin, renamed = job("Energy Lead", n=3), job("Energy Buyer", n=4), job("Energy New Name", n=5)
    lost = job("Director, Dropped", "Target", n=13, host="target")
    dropped, at_target = job("Energy Clerk", n=6), job("Energy Clerk", "Target", n=7, host="target")
    relisted = job("Energy Closed", n=8)
    others = [job("Welder", n=9), job("Energy Intern", n=10)]
    failed, copy = job("Energy Unscored", n=11), job("Energy Manager", n=12)
    copy.location = "Austin"   # another requisition: scored on its own text
    again = job("Energy Manager", n=2)
    again.location, again.url = "Boise", again.url + "-1"   # Workday posted R2000 twice
    flagged = job("Energy Flagged", n=14)
    rec = lambda j, **kw: {"title": j.title, "company": j.company, "url": j.url, "score": 55, **kw}  # noqa: E731
    seen = {tracked.job_id: rec(tracked),
            "other-city": {**rec(twin), "url": "https://indeed.com/viewjob?jk=1"},
            "old-name": {**rec(renamed), "title": "Energy Old Name"},
            "owner-closed": {**rec(relisted), "owner_closed": True, "active": False},
            "same-title": {**rec(relisted), "url": "https://indeed.com/viewjob?jk=2"},
            flagged.job_id: {**rec(flagged), "rescore": "scored without its description"},
            failed.job_id: {k: v for k, v in rec(failed).items() if k != "score"}}
    screened = {dropped.job_id: "2026-12-01", at_target.job_id: "2026-12-01", lost.job_id: "2026-12-01"}
    got = workday_cache.unscored([rescue, passes, tracked, twin, renamed, dropped, at_target, relisted,
                                  failed, copy, again, flagged, lost] + others, RULES, seen, screened)
    assert got == [[at_target], [passes, relisted, failed, copy, flagged], [], [rescue]]


def test_descriptions_are_reused_capped_and_fill_pay(monkeypatch):
    monkeypatch.setattr(workday_cache, "PROBE_GAP", 0)
    monkeypatch.setattr(workday_cache, "DESCRIPTIONS_PER_RUN", 2)
    monkeypatch.setattr(workday, "_gave_up", set())
    asked = []
    monkeypatch.setattr(workday_cache.descriptions, "_workday",
                        lambda url: asked.append(url) or "Salary range: $150,000 - $180,000 per year")
    known, a, b, over = (job(t, n=i) for i, t in enumerate(["K", "A", "B", "C"], 1))
    workday_cache.add_descriptions([[known, a, b, over]], {known.url: ("kept text", "$1")})
    assert asked == [a.url, b.url]
    assert known.description == "kept text" and over.description == ""
    assert "150,000" in a.pay and "180,000" in a.pay and known.pay == "$1"


@pytest.mark.parametrize("text,pay", [
    ("The salary is $150,000 - $200,000 a year", "$150,000 - $200,000"),
    ("Pay: $45 - $60 per hour", "$45 - $60 per hour"),
    ("Pay: $160K - $190K", "$160K - $190K"),
    ("Pay is based on experience and internal equity. $99,900.00 USD - $137,400.00 USD Annual", "$99,900–$137,400"),
    ("the pay range is between $98,400.00 and $164,000.00. The", "$98,400–$164,000"),
    ("contracts between $50,000 and $100,000,000 in value", ""),
    ("Approve purchases between $10,000 and $50,000. Salary range: $180,000 - $220,000 per year",
     "$180,000 - $220,000"),
    ("Sign-on bonus of $10,000 - $20,000. Base salary is $185,000", ""),
    ("Good pay. A sign-on bonus between $30,000 and $40,000", ""),
    ("Owns a program of $500,000 to $5 million", ""),
    ("Awards of $50,000 - $100,000,000", ""),
    ("Pay starts at $99,900.00", ""),                        # a single figure
    ("Manages capital projects of $5-10 million", ""),
    ("A $20 to $40 million budget", ""),
    ("A $2 to $3 billion portfolio", ""),
])
def test_only_a_salary_range_is_stored_as_pay(text, pay):
    assert workday_cache.salary_range(text).startswith(pay) and bool(workday_cache.salary_range(text)) == bool(pay)


def test_pay_at_the_end_of_a_long_description_is_kept_and_work_mode_is_left(monkeypatch):
    monkeypatch.setattr(workday, "_gave_up", set())
    monkeypatch.setattr(workday_cache.descriptions, "_workday",
                        lambda url: "This is a hybrid role. " + "x " * 6000 + "Salary: $140,000 - $160,000")
    j = job("A")
    workday_cache.add_descriptions([[j]], {})
    assert len(j.description) == workday_cache.DESCRIPTION_CHARS
    assert "160,000" in j.pay and j.work_mode == ""


def test_earlier_groups_are_asked_first(monkeypatch):
    monkeypatch.setattr(workday_cache, "PROBE_GAP", 0)
    monkeypatch.setattr(workday_cache, "DESCRIPTIONS_PER_RUN", 2)
    monkeypatch.setattr(workday, "_gave_up", set())
    asked = []
    monkeypatch.setattr(workday_cache.descriptions, "_workday", lambda url: asked.append(url) or "text")
    other = job("A", n=1)
    t1, t2 = (job(t, "Target", n=n, host="target") for t, n in (("B", 2), ("C", 3)))
    workday_cache.add_descriptions([[t1, t2], [other]], {})
    assert asked == [t1.url, t2.url]


def test_a_tenant_refused_earlier_takes_no_slot(monkeypatch):
    monkeypatch.setattr(workday_cache, "PROBE_GAP", 0)
    monkeypatch.setattr(workday_cache, "DESCRIPTIONS_PER_RUN", 1)
    monkeypatch.setattr(workday, "_gave_up", {"acme.wd1.myworkdayjobs.com"})
    monkeypatch.setattr(workday_cache.descriptions, "_workday", lambda url: "text")
    a, b = job("A", n=1), job("B", n=2, host="other")
    workday_cache.add_descriptions([[a, b]], {})
    assert (a.description, b.description) == ("", "text")


def test_a_tenant_that_refuses_is_not_asked_again(monkeypatch):
    monkeypatch.setattr(workday_cache, "PROBE_GAP", 0)
    gave_up = set()
    monkeypatch.setattr(workday, "_gave_up", gave_up)
    asked = []

    def refuse(url):
        asked.append(url)
        if "acme" in url:
            gave_up.add("acme.wd1.myworkdayjobs.com")
            return ""
        return "text"
    monkeypatch.setattr(workday_cache.descriptions, "_workday", refuse)
    a1, a2, b = job("A", n=1), job("B", n=2), job("C", n=3, host="other")
    workday_cache.add_descriptions([[a1, a2, b]], {})
    assert asked == [a1.url, b.url] and b.description == "text"


def test_a_description_failure_still_publishes_the_postings(monkeypatch):
    monkeypatch.setattr(workday_cache, "_raw", lambda repo, path: {})   # no filter rules: raises
    monkeypatch.setattr(workday, "fetch_direct", lambda config: [job("Energy Manager")])
    assert [j["title"] for j in workday_cache.build("owner/repo")["jobs"]] == ["Energy Manager"]


def test_a_board_with_refused_searches_stays_partial_through_the_cache(monkeypatch):
    part = {"ok": True, "count": 1, "error": "429", "tried": 7, "failed": 2}
    serve(monkeypatch, cache(boards={"workday:acme": part}))
    workday.fetch(CONFIG)
    assert health._current["workday:acme"] == part


def test_a_late_cache_gets_a_banner_and_a_subject_flag():
    from src import notify
    late = [{"source": "workday-cache", "status": "failed", "count": 900,
             "error": "last fetched 31h ago; the daily fetch did not publish",
             "unread": "", "missing": "", "last_results": "2026-12-21"}]
    body = notify.build_digest([], health_summary=late)
    assert "Workday postings are stale**: last fetched 31h ago" in body
    assert notify._outage_flag(late) == " · ⚠️ workday cache late"
    fresh = [{**late[0], "status": "ok", "error": None}]
    assert "stale" not in notify.build_digest([], health_summary=fresh)
    assert notify._outage_flag(fresh) == ""
    # Not used at all (past CACHE_MAX_AGE_HOURS): an outage, not a late cache.
    unused = [{**late[0], "count": 0, "error": "stale: fetched 2026-12-18T03:00"}]
    assert notify.cache_late(unused) is None


def answers(monkeypatch, *replies):
    """requests.get gives `replies` in turn (an exception is raised); returns the waits taken."""
    replies, waits = list(replies), []

    def get(url, **kw):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        resp = requests.Response()
        resp.status_code, resp._content, resp.url = reply[0], reply[1], url
        return resp

    monkeypatch.setattr(workday_cache.requests, "get", get)
    monkeypatch.setattr(workday_cache.time, "sleep", waits.append)
    return waits


def test_a_passing_github_failure_is_asked_again(monkeypatch):
    waits = answers(monkeypatch, (503, b"Backend.max_conn reached"),
                    requests.exceptions.ChunkedEncodingError("cut off"),
                    requests.ConnectionError("reset"), (429, b""), (200, b'{"a": 1}'))
    assert workday_cache._raw("o/r", "config.json") == {"a": 1}
    assert waits == list(workday_cache.RAW_WAITS[:4])


def test_a_github_failure_that_lasts_is_raised_after_the_last_wait(monkeypatch):
    n = len(workday_cache.RAW_WAITS)
    waits = answers(monkeypatch, *[(503, b"")] * (n + 1))
    with pytest.raises(requests.HTTPError):
        workday_cache._raw("o/r", "config.json")
    assert waits == list(workday_cache.RAW_WAITS)


def test_a_missing_file_is_not_asked_for_again(monkeypatch):
    waits = answers(monkeypatch, (404, b""))
    with pytest.raises(requests.HTTPError) as e:
        workday_cache._raw("o/r", "state/screened_out.json")
    assert e.value.response.status_code == 404 and waits == []
