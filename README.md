# Job Watcher

Daily monitor for manager-to-director roles in **power project development
and origination, on-site and behind-the-meter generation, and data center
power** — developers and IPPs, infrastructure funds, data center operators,
and industrial operators building their own generation.

Scrapes job boards daily via GitHub Actions, filters and dedupes, scores
each new posting for fit with Claude, posts a GitHub Issue digest, and
renders a dashboard on GitHub Pages.

## How it works

```
jobspy (Indeed/Glassdoor/ZipRecruiter/Google Jobs)
hyperscaler APIs (Microsoft/Amazon/Google/Meta careers)
ATS boards (Greenhouse/Lever/Ashby — curated ecosystem companies)
Workday / SuccessFactors boards (Brookfield, Blackstone, Vantage, Equinix,
  GE Vernova, Bloom Energy, NiSource, AltaGas, SOLV, PG&E, NextEra)
careers-site APIs (Radancy/HiBob/ADP/Jibe/SmartRecruiters/Breezy —
  Applied Digital)
  → keyword filter + title exclusions (+ a priority-topic flag, stored only)
  → title screen: Haiku judges new postings' title+company, dropping obvious
    misfits and rescuing keyword-rejected titles that carry a leadership or
    role-type signal (rescue_title_keywords); ≤600 titles/run (screen.py).
    Titles whose verdict could change nothing are not judged
  → dedupe vs state/seen_jobs.json  (committed each run)
    One record per opening: two postings with different employer ids are two
    openings, even under one title; one requisition on two sites, in several
    cities or on Indeed is one. Without ids to compare, the same title at the
    same company is one (util.Opening, state.Tracked)
  → Claude triage: fit band vs profile.md + feedback (Sonnet, batched)
  → GitHub Issue digest (sorted by score) + docs/index.html dashboard
```

- **Schedule** (owner, 2026-12-30): once a day, in the evening. The laptop's
  "Workday cache" task starts the run (`workflow_dispatch`) after it
  publishes, about 7:45 PM Pacific, so the digest uses same-day Workday
  data. `.github/workflows/daily.yml` keeps a backup cron at 06:37 UTC for a
  night the laptop is off; it skips itself when the pipeline succeeded on
  main in the last 20 hours. After a late backup digest, the next evening's
  may wait a day (digests are 12 hours apart); nothing found is lost. Manual runs: the Actions tab, with `dry_run`
  (no digest, nothing committed) and `force_digest` (send inside the 12-hour
  gap between digests), as in Job-watcher's README.
- **Notifications**: each run with new postings opens a GitHub Issue labeled
  `job-digest`. Watch the repo (or install the GitHub mobile app) to get
  push/email notifications. No extra secrets needed.
- **State**: `state/seen_jobs.json`, pruned after 180 days, so only
  never-before-seen postings surface.
- **Run archive**: every run uploads `run-archive-<run id>`, kept 90 days:
  every posting fetched, its path through the gates (passed, rescued,
  restored, keyword reject, screen drop, ...), its outcome and band, and its
  description
  (`src/run_archive.py`). Not committed. It is how a missed role is traced.
- **Evaluation**: `eval/README.md`. The application benchmark
  (`eval/applications.json`, `python -m src.app_benchmark`) is checked by
  CI. The week's first digest also names chronic source failures (3+ runs; none
  retired automatically), unclassified applications, and a random sample
  of postings to grade with one tap (`eval_sample_size`). Screen drops
  record the prompt, profile and model they were given under; stale ones
  are judged again, ≤`screen_rejudge_per_run` (120) a run. Tier 1
  screening (`tier1_employers`, `tier1_permissive`) is off with an empty
  list until Jess names her Tier 1 employers.

## Setup

1. **Enable GitHub Pages**: repo Settings → Pages → deploy from branch,
   folder `/docs`. The dashboard then lives at
   `https://gabjew90.github.io/Jess-job-board/`.
2. **Add the triage secret**: run `claude setup-token` on your own machine
   (requires a Claude subscription), then save the token as a repo secret
   named `CLAUDE_CODE_OAUTH_TOKEN` (Settings → Secrets and variables →
   Actions). No API key billing — triage runs on your subscription. Without
   the secret, runs still work; digests are just unscored.
3. **Tune `config.json`**: search terms, keyword filter, title exclusions,
   ATS boards, retention. `profile.md`
   is what postings are scored against — keep it current.

## Running locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m src.main
```

Without `GITHUB_TOKEN` set, the digest is printed to stdout instead of
posted. `data/latest_run.json` holds the current run's new postings with
descriptions (input for the triage step).

## Adding / fixing sources

**Workday is fetched from the owner's laptop.** Workday refuses cloud
networks (GitHub's runners included) with a bot challenge but answers a
home connection. A Windows scheduled task on the laptop runs, from a
Job-watcher clone, once a day:

    git pull -q --ff-only origin main
    python -m src.workday_cache --repo gabjew90/Job-watcher --repo gabjew90/Jess-job-board --publish
    timeout /t 360 /nobreak
    gh workflow run daily.yml -R gabjew90/Job-watcher || echo DISPATCH FAILED
    gh workflow run daily.yml -R gabjew90/Jess-job-board || echo DISPATCH FAILED

The runs start whether or not the fetch published: Workday postings are
then a day old and flagged, and every other source is read on GitHub as
usual.

It runs the Workday searches and closure checks for both boards, reads the
description of each new posting the daily run may score (up to 250 a night
per board, target employers first), and pushes the result to Job-watcher's `workday-cache` branch; each repo's
`workday_cache_url` points at its file there. A cache older than 48 hours
is ignored: the run then asks Workday directly, and the digest lists
`workday-cache` as a failed source.

**Workday employers are also on the Indeed watch (2026-11-29).** Workday
answers automated requests with a Cloudflare bot challenge, so most
`workday_boards` fail on most runs. Until `workday:*` health recovers,
those employers are listed in `indeed_company_watch` as well; remove them
from the watch when their boards answer again.

**Axiom has its own Workday site (2026-12-14).** Flex's tenant serves two
careers sites. `Careers` lists Flex's roles and only shop-floor postings for
the Axiom spin-off; `AXIOM_Careers` lists all of Axiom's, including the
manager and director roles (442 US postings listed on 2026-12-14, 358 after
same-title, same-location copies collapse; under the brands
Axiom, Crown Technical Systems, Anord Mardix, Electrical Power Products and
JetCool). Both are `workday_boards` entries with facet sets. A tenant's
second site sets `"label"` (`flextronics-axiom`), which names its
source-health key `workday:<label>`; without it the two sites would share
`workday:flextronics` and hide each other's failures. Facet ids differ
between the two sites: read them from that site's own search response.
"Axiom Solutions International" stays on the Indeed watch as a second path.

**Workday `site_aliases` (2026-12-14).** Indeed's apply links for Flex and
Axiom name the site `flextronics`, which has no public pages ("Page not
found"); the same posting opens under `Careers`. A Workday board's
`site_aliases` lists such site names, and `util.workday_public_url` moves a
link under one to the board's `site`, at fetch and for links already in
state. Add an alias only after opening a rewritten link in a browser.

**`indeed_search_terms` (2026-12-14).** Optional extra phrases for the
Indeed keyword searches only. `search_terms` is also sent to every Workday,
SuccessFactors, career-site and hyperscaler board, so a phrase added there
costs one request per board per run; a phrase added here costs one Indeed
search, and reports its own health as `jobspy:indeed:<phrase>`. This board
does not set it.

**CEDAR dropped (2026-12-21).** CEDAR's Workday site
(chirisatechnologyparks) has shown Workday's maintenance page since
2026-12-05; its board is removed and its one listed role closed. Add the
board back if the site returns. Shared code from the same change: an
Eightfold site that refuses a run's first search is asked again once after
60s, and an optional `microsoft_terms` list replaces `search_terms` for the
Microsoft searches (this board does not set it).

**Coverage doctrine**: every company worth watching either has a direct
board entry (`ats_boards` / `workday_boards` / `successfactors_boards` /
`career_sites`) OR belongs in `indeed_company_watch`, which runs a targeted
`company:"X" (energy OR power OR "data center")` Indeed query per company
each run — topic searches cap at 25 ranked results and routinely bury
individual employers' postings. The digest's 🔭 coverage-suggestions
section surfaces new candidates automatically.

**ATS boards** (most reliable source — stable public JSON): add an entry to
`ats_boards` in `config.json`. Find a company's board slug from its careers
page URL, or probe:

```
https://boards-api.greenhouse.io/v1/boards/<slug>/jobs
https://api.lever.co/v0/postings/<slug>?mode=json
https://api.ashbyhq.com/posting-api/job-board/<slug>
https://api.rippling.com/platform/api/ats/v1/board/<slug>/jobs   # "provider": "rippling"
```

A Greenhouse board on the EU host (`job-boards.eu.greenhouse.io/<slug>`)
is read through the same API as any other board. `"region": "eu"` on its
entry only sets the host of the links built for embedded boards.

**JavaScript-rendered careers sites** (`career_sites` in `config.json`):
employers whose careers pages carry no postings in their HTML — plain
`requests` sees an empty shell, and they used to reach the digest only via
Indeed. Every such page is fed by a JSON endpoint; `src/sources/career_sites.py`
fetches four vendor platforms directly (Radancy, HiBob, ADP WorkforceNow,
Jibe/iCIMS). No browser runs in the pipeline. To wire a new employer, find
its endpoint with a headless browser's network capture:

```bash
npm i -g playwright && npx playwright install chromium
NODE_PATH="$(npm root -g)" node scripts/probe_careers_site.js https://careers.example.com/jobs
```

(`NODE_PATH` because Node never resolves `require()` from the global
`node_modules` on its own; a local `npm i playwright` works without it.)

It prints the page's job links and every API-shaped response (URL, status,
first bytes). The call carrying the postings names the platform: a
`jobsapi-google.m-cloud.io` search is Radancy (config `tenant` = the uuid in
its `companyName` parameter), `*.careers.hibob.com/api/job-ad` is HiBob
(`slug` = subdomain), `workforcenow.adp.com/.../job-requisitions` is ADP
(`cid`/`ccId` from the page URL), `/api/jobs?keywords=` is Jibe (`base` =
the careers host), `api.smartrecruiters.com/v1/companies/<id>/postings`
is SmartRecruiters (`company_id` = that id), `{slug}.breezy.hr/json` is
Breezy (`slug` = the subdomain; descriptions come from each posting
page). A page that lists its openings as plain HTML with no
ATS at all (Flux Power's HubSpot page) uses the `page` provider: a
`title_pattern` regex whose group 1 is the title, plus optional
`location_pattern` and `link_pattern` searched in the HTML after each
title; a title with no link is skipped. A platform not in the module
needs a new fetcher there, same shape as the others. Not every site yields: Tesla sits behind Akamai
and denies datacenter IPs even to a real browser.

**Fixing a broken hyperscaler fetcher** (they use undocumented endpoints
that move when sites redesign): open the career site's search page in a
browser, DevTools → Network tab → filter XHR/Fetch, run a search, and find
the request returning job JSON. Copy its URL and params into the matching
fetcher at the top of `src/sources/hyperscalers.py`. Verified endpoints as
of 2026-08 are noted there — e.g. Microsoft moved from
`gcsservices.careers.microsoft.com` to the Eightfold-powered
`apply.careers.microsoft.com/api/pcsx/search` in 2026.

## Notes

- Glassdoor/ZipRecruiter block datacenter IPs (Cloudflare) — expect
  `SOURCE FAILURE` warnings for them on most runs; each (site, search-term)
  pair is isolated so the rest of the run is unaffected. Meta similarly
  rejects non-residential traffic, so its fetcher ships disabled
  (`hyperscalers.meta` in config).
- Microsoft search results carry no descriptions, so a new role's is fetched
  from the per-job API. Microsoft refuses busy clients, so a fetch sends at
  most 24 requests: the first page of every search, one deeper page each while the
  pilot runs (`state/microsoft_pilot.json`), then descriptions.
- Amazon pay ranges are NOT capturable: amazon.jobs renders them via a
  JavaScript widget from an internal API — they appear in no fetchable
  text (search API, page HTML, or per-job JSON). Amazon rows show blank
  pay by design; check the posting page.
- Source health: `ok`, `empty` (answered, nothing found), `truncated` (every
  search answered, but some had more results than were read), `partial`
  (some searches failed; what the others found is kept, and a careers
  site that refuses one gets no more searches that run) or `failed`, on the board and, unless `ok` or
  `truncated`, in the digest. The board's "Left unread" column compares
  results read with the site's own totals; searches overlap and most unread
  results are irrelevant, so it is not a count of missed roles. The run log
  names each cut search (`UNREAD`); for Workday that is the laptop task's log. A day with no new or closed postings sends no digest unless a main
  feed is down (Indeed, the Workday cache, a hyperscaler, or most boards of
  one provider).
- Posting liveness: a posting closes only when its source says it is gone on
  two looks at least 12 hours apart, never on a timer. A board that fails
  to answer proves nothing, and one that suddenly lists nothing or loses
  most of its postings must stay that way for a week. A renamed posting is
  recognised by the board's own id. A top or strong role that reopens is in
  the next digest, marked "open again". Full-list sources (ATS boards; Radancy/HiBob/ADP/Breezy
  careers sites; the Edged feed) are snapshot-diffed exactly; keyword-search
  sources are probed each run (Indeed by job key through its API, Workday
  through the CxS job endpoint, SuccessFactors by its error-page redirect,
  Amazon and SmartRecruiters by 404, Jibe by req_id search, Microsoft and
  Google as before). A probe that reports most of a source dead in one run
  is treated as broken and closes nothing.
- Filter recall is audited, not assumed: once a week the digest samples
  ten postings the title screen (or, without the CLI, the keyword filter)
  turned away before scoring, alongside ten auto-archived ones. Rejects
  never reach state, so that sample is the only view of what the filter
  loses. Screen drops are remembered in `state/screened_out.json` (60
  days) so a title is judged once, and a remembered drop binds on every
  later run — until 2026-09-18 it did not, and 962 of 5,178 tracked
  records were postings the screen had already turned away. It does not
  bind a role already tracked, which could otherwise never reopen when it
  came back under a new location.
- Board discovery proves identity before wiring a company's board into
  `config.json`: Greenhouse states the organization's own name and a
  mismatch rejects the board however well its titles line up; Ashby and
  Lever state none, so there two distinct known titles must match, one
  exactly, at least one carrying a non-generic word. (The name check is
  deliberately not `util.company_key`, which collapses a name to its first
  word — under it "Hive Systems" and "HIVE Digital" are the same company.)
- Both model gates have regression evals (`python -m src.eval_runner`,
  CI on any change to the prompts, rubric or feedback). Scoring
  (`eval/cases.json`) grades the band production stores, since
  `triage.score` applies the code-side policy. The title screen
  (`eval/screen_cases.json`) is graded asymmetrically: keeping a posting
  that should drop costs one scoring call (WARN), dropping one that
  should keep loses the role outright, because the screen decides without
  a description and remembers its answer. It is also a sampled
  classifier: at 97% per-judgement accuracy, demanding a clean sweep of
  27 judgements would fail 44% of runs on luck alone, so the run fails
  instead on a case dropped in EVERY pass (reproducible, so real) or on
  the keep rate falling below 23/27. A case kept in some passes but not
  all prints as UNSTABLE — a prompt smell, not a build break.
- No LinkedIn scraping. No auto-applying. Discovery and scoring only.
