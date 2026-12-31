# Evaluation

Three measures, kept apart so the board is not tuned against the same data
it is judged on.

## 1. Application benchmark (`applications.json`)

Every submitted application, classified once by hand into one of ten causes
(never collected; collected too late; rejected by keyword filtering, title
screening or a remembered verdict; inadequate description; under-ranked by
the scorer; correctly ranked but not surfaced; correctly surfaced before
application; insufficient historical evidence). Each case carries its
evidence; where the evidence is missing the case says so and no cause is
inferred. `events` lists failures on the way that were later undone (a
screen drop that a fix reversed).

- `python -m src.app_benchmark` prints the counts, replays today's
  deterministic gates on every case, and lists submitted applications not
  yet classified with what the stored evidence suggests.
- `tests/test_app_benchmark.py` fails CI if a change would lose an
  applied-to role before the scorer.
- The week's first digest lists unclassified applications. The apply-job skill's
  last step adds each new submission.
- The run archive (90-day artifact per run, `src/run_archive.py`) is what
  turns "insufficient historical evidence" into a cause for applications
  from now on: it records every fetched posting's path
  through the gates and, apart from it, its outcome and band.

Applications are chosen by the owner and rules get fitted to them, so this
measure flatters any change made with it in view. Hence 2.

## 2. Independent sample (`src/eval_sample.py`)

The first digest of each week shows `eval_sample_size` postings drawn at random
from the week's new records, spread over the bands weakest first (weak,
possible, strong, misfit, top), with two links each: ✓ yes / ✗ no, "would
you want to see this?". A tap opens a pre-filled issue titled `eval:`;
the owner taps Create. Those issues never reach the scorer (feedback reads
only `feedback` issues), so grading does not move the board it measures.
`python -m src.eval_sample` tallies them: precision of top and strong, and
how many possible, weak and misfit postings were wanted (under-ranking).

Drawn only from scored records: postings turned away before scoring are
covered by the weekly "skipped titles" check and, for applications, the
run archive.

## 3. Jess's feedback (5-10 postings a week)

Design, for the least effort that still gives a usable signal:

- **What she sees**: the week's first digest's "Weekly sample" section with
  `eval_sample_size: 5` in her config, then the seven postings of section 4.
  Twelve rows, each with ✓ / ✗, within 5-10 minutes a week; nothing to write.
- **How it is used**: the tally is a measurement, not a rule. When it shows
  a pattern (several ✓ on weak postings of one kind, or ✗ on top ones), a
  development session proposes a profile or feedback change and checks it
  against her benchmark before it is made; `profile.md` and `feedback.md`
  still change only on her word.
- **Her own one-tap verdicts** (👍 / 👎 / 🚫 / ✅ on the board) stay as they
  are: they steer scoring directly. The sample is for measuring; verdicts
  are for steering.
- **Applications**: when she applies to something, a ✅ on the board, or a
  line in an `applications/log.md` like Gabriel's, lets her benchmark grow
  the same way.
- **If she skips a week**, nothing breaks: the next week draws a new
  sample.

## 4. Filtering and discovery (`src/eval_tracks.py`)

The sample in section 2 (track A) draws only from stored, scored postings. It
says nothing about postings the filters rejected or never fetched. Two more
draws go out with the first digest of each week (owner, 2026-12-21):

- **B, filtering** (`eval_reject_size`): postings turned away, from the run
  archive: keyword rejects at priority employers, fresh screen drops,
  remembered drops at priority employers, unconventional titles whose text
  names the domain, and any keyword reject. Five groups for four slots: a
  different one goes without each week.
- **C, discovery** (`eval_absent_size`, `coverage_sitemaps`): three employers a
  week, in rotation. Thirty postings from the employer's own sitemap, about 24
  with a relevant-looking title and the rest any title, each at random, are
  looked up in the run's fetch, the stored records and the remembered drops. Production never reads
  these sitemaps, so its search terms, endpoints and paging play no part.
  Up to three that are in none of them are shown for a grade.
  Postings are matched by the employer's own id, read only from the parts of
  a link that hold one (`_ids`), then by title.

Reading them:

- Count each group apart. B's groups are picked to find mistakes; their
  combined rate describes nothing.
- The two title groups are counted apart: together they overstate relevant
  titles and are not a coverage rate for the employer. When the employer's
  own source failed or came back empty that run, none of its postings are shown for a grade.
- "Unclear": the title is on record under another id. "Not on record (old
  or undated)": on the board under no id or title, but posted before
  2026-11-22 or without a usable date, so it may be among the title-screen
  drops of that time, which kept no title (they expire by 2027-01-20). It is
  shown for a grade as `C:absent_old`: a "yes" is a miss, its cause unknown.
  "Posted too recently": some date on the page is under two days old, so
  the next fetch may bring it.
- A page's date is the earliest it gives, and still may be a restamp. When
  half an employer's pages carry one date, that date is not used (Equinix).
- "Not fetched" is not "missed": searches by term leave out most of a
  large employer on purpose. Only a "yes" makes one a miss.
- A miss needs its cause established before a fix. The first one (Trane
  Technologies' "Product Management Leader - CDU", JR-3747, Dallas, Workday
  start date 2026-05-04) is in no saved Workday fetch (21, from 2026-11-29 to
  12-21), stored record or titled drop. Measured on 2026-12-21, its page was
  live and open, but Workday's own search returned it for none of our ten
  terms, its title or its id, while two other ids were found. Seven terms were
  read to the end, so reading further would not have found it that day. Why it
  was never collected before is unknown.
- Nothing here extends beyond the employers sampled: no rate for the market,
  or for employers of the same kind.
- The numbers are small. Zero "yes" in 20 rejects still allows a true rate of
  about 14% (95% upper bound). Say so rather than "none missed".
- `state/eval_log.json` holds everything shown. Shown and not graded is
  unknown, not "no". An employer that could not be checked is unknown too.
- Not measured by C: employers whose sitemap refuses the run or does not
  exist (Tesla, Schneider Electric), Meta (its robots.txt prohibits
  automated collection), and those with no sitemap wired in: Google, Amazon,
  Oracle, Vertiv, Eaton, Flex, Vantage, Aligned and the small direct boards.
- Neither draw uses a rating, a model or the config's terms, and no grade
  reaches the scorer.

`python -m src.eval_sample` tallies all three. All three together are 12
postings a week, one tap each.

## 5. Four-week stabilization (from the merge of Phase 0, 2026-12-21)

No architecture work until the review unless production breaks. Each live run
appends a row to `state/metrics.json` (`src/metrics.py`).

| Question | Where it comes from |
|---|---|
| Relevant postings recovered from rejects | "yes" in B; `second_look` rated Top or Strong |
| Relevant postings absent from the board | "yes" in C |
| Top/Strong ranking quality | A, per band |
| Posting to discovery and notification | `fits`: `posted`, `found`, and the first row with `digest: true` from then on |
| Re-judged reversals and their ranking | `ratings_by_path` (`restored`, `dropped_again`), `second_look` |
| Scoring usage and runtime | `scored`, `scoring_calls`, `screen`, `minutes` |
| Source incidents | `failed_sources`; chronic ones in the digest |
| Maintenance effort | merged PRs and commits since the merge, repairs apart from the rest |
| Value of each channel | `fits`, with every channel in `channels` and later in `channels_of_recent_fits`; a single one after 14 days is that channel's own |

`posted` is null when the source gives no date: unknown, not zero days.

For the review on 2027-01-18 (owner, 2026-12-21):

- Report apart, never as one figure: **discovery** (did we collect it, and
  how long after `posted`), **ranking** (what it was rated), **notification**
  (`found` to the digest that carried it, and the share out by the day after
  posting) and **application attribution** (did he apply because of the
  board; `eval/applications.json`, `surfaced_before_he_found_it`).
- Also: rejects that later proved relevant, relevant postings missing from
  the inventory, gaps by employer, repeated incidents and maintenance effort.
- Every figure behind an architectural decision names its source records and
  the code, saved query or written calculation that reproduces it.

## Screening experiment (`screen_experiment.py`)

An offline comparison (owner, 2026-12-30) of the title screen with two other
ways to decide what the scorer reads: the same screen shown a short
responsibilities excerpt, and a fixed rule that sends selected roles past
it. It reads saved run archives and changes nothing on the board. Run it
from the Actions tab: "Scoring eval" with `screen_experiment_runs` set to
the daily run ids to use. The result is the `screen-experiment` artifact.
