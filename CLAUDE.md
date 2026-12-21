# Working on this repo

- **Code review at every milestone (owner, 2026-10-01).** Before merging a
  feature, a fix, or a batch of related changes, run the `code-review`
  skill on the diff (`/code-review high`), fix every confirmed finding,
  re-run `python -m pytest -q tests`, and only then merge. Say in the PR
  what the review found and what was fixed.
- **Shared code.** `src/` is shared with gabjew90/Job-watcher. Port fixes
  there too, keeping the shared files identical; only `REPO` in
  `src/dashboard.py` and each repo's config and owner files differ.
- **Owner-curated files.** `profile.md` and `feedback.md` change only on
  the owner's word. A `feedback.md` rule that cites an issue needs an eval
  case in `eval/cases.json` (enforced by `src/eval_runner.py`).
- **Model cost.** This watcher shares a Claude subscription with
  Job-watcher; do not add runs or per-posting model calls without asking.
- **Reproducible figures (owner, 2026-12-21).** A number used to justify a
  material architectural decision must be reproducible from code, a saved
  query or a written calculation, with its source records named.
- **Verify against live data.** Check claims about postings, boards and
  scores against `state/`, the live pages, and the code before acting.

## Where things run

- **GitHub Actions** runs the daily pipeline (fetch, screen, score, board,
  digest). It must not depend on any personal device.
- **The owner's laptop** (Windows, home connection) does what a cloud
  network cannot:
  - the daily Workday fetch, a scheduled task named "Workday cache" that
    runs `python -m src.workday_cache ... --publish` from a clean clone of
    Job-watcher's `main`, covers this board too, and pushes to
    Job-watcher's `workday-cache` branch (README,
    "Adding / fixing sources"). Workday refuses cloud networks with a bot
    challenge; never try to get past a challenge (no browser tricks,
    changed headers, proxies). A refused site is reported, not worked
    around.
- **Development** (fixes, features, review, merge, checking live runs) is
  done by one agent session at a time, on the laptop or in the cloud. On
  the laptop it works in a second clone, never the scheduled task's clone.
- **Flow for a change:** branch, tests, code review (first rule above),
  one PR per repo with shared `src/` identical, merge, then check the next
  live run's `state/source_health.json` and digest.
- **Durable knowledge goes in the repo** (this file, README, issues), not
  in a chat. Private files (Jess's resume, personal details) stay out of these public repos.
