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
  `eval_sample_size: 8` in her config. Eight rows, each with ✓ / ✗. About
  two minutes a week; nothing to write.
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
