# LLM eval suite

Checks that onboarding (explore + generate) still gets the right answer after a prompt change or a
model change. Unlike `tests/`, it calls the real LLM, uses the live web, costs tokens and takes
minutes, so run it before shipping a prompt/model change, not on every edit.

## Run it

Needs Docker Desktop running and the sandbox image built once:

```
docker build -t job-scraper-sandbox:latest sandbox/
uv run python evals/run.py                                  # every case, 3 runs each
uv run python evals/run.py --cases pancake,bebercamp --runs 1
uv run python evals/run.py --effort low --tag low-effort    # try a settings change
uv run python evals/run.py --refresh-truth                  # re-fetch the expected answers first
uv run python evals/run.py --parallel 2                     # two different sites at a time
uv run python evals/run.py --truth-only                     # only re-fetch them (no LLM, ~1 min)
uv run python evals/report.py evals/runs/<timestamp>        # re-print a report
uv run python evals/report.py evals/runs/<timestamp> --save-baseline
uv run pytest                                               # unit tests, incl. the scoring itself
```

Runs go one at a time (or `--parallel N` different sites at once; one site's runs never overlap)
with prod's settings (`gpt-6-luna`, effort `medium`, headed browser,
`SLOWMO=300`); `--model` / `--effort` override them. A browser window opens during each explore.
Nothing is written to Mongo: results, generated code and logs go to `evals/runs/<timestamp>/`
(gitignored).

## How one run is scored

1. **Expected answer**: read from the case's `truth.json`. It is fetched live only the first
   time, or with `--refresh-truth`: the reference scraper runs in the sandbox (for a no-openings
   case, the page is checked for its empty-state text). Reusing it means runs on different days
   compare against the same answer; refresh it when the live site has clearly moved on. If a
   fetch fails, the case is skipped, not failed. The report flags a baseline that was scored
   against a different truth date.
2. **Onboard**: `explore()` then `generate()` in a child process, stopped after the case's
   `max_secs` (30 min if unset). Going over budget is a `fail`, so a run that wanders is cut off in
   minutes instead of half an hour.
3. **Scrape**: if prod would store the result, the generated code runs in the sandbox, under the
   same budget, and its jobs are normalised.
4. **Grade** (`grade.py`):

| verdict | meaning |
|---|---|
| `pass` | finalized scraper, ≥ 90% of expected titles found, ≥ 90% of its jobs are real |
| `fail` | wrong answer, onboarding failed, a no-openings site not recognised as one, "no openings" claimed on a site that has jobs, onboarding crashed / ran past 30 min, or the generated scraper raised or hung when re-run (graded on the jobs it produced first) |
| `safe_miss` | zero jobs where that is acceptable (themednet) |
| `hard_fail` | fake jobs: any job on a no-openings site, or a themednet job that is neither on Ashby nor titled like a real Ashby job |
| `infra` | rate limit / network / Docker down, or the eval's own re-scrape step failed (worker crash): not counted |

Jobs that repeat a `job_ref` are counted once, as prod stores them. If the final re-scrape did
not finish, the jobs from generate's own verify run are checked for fakes too. `run.py` refuses to
start when Docker is not running.

`report.py` prints pass counts per case next to the saved baseline for the same model + effort.
It exits 1 on any hard fail, and on an **invalid** run: a case in the run's case list with no
counted runs (never ran, all skipped or all infra), which also blocks `--save-baseline`. It flags
(does not fail) a case that dropped from all-pass to ≤ 1/3: with 3 runs per case one unlucky run
is normal noise, so confirm a flag by re-running that case. Ctrl-C stops the current child process
too.

## Cases

One folder per site in `cases/`:

```
cases/<name>/
├── case.json      # seed URL, cpc_id, what a correct answer looks like
├── reference.py   # trusted scraper, checked by hand against the live site (sites with jobs)
└── truth.json     # saved expected answer, written by --truth-only / --refresh-truth
```

| case | what it covers | expected |
|---|---|---|
| `forourclimate` | Greenhouse board, detail page per job | reference (22 jobs on 2026-12-11) |
| `bebercamp` | custom Webflow page, one page | reference (13 jobs on 2026-12-11) |
| `pancake` | page that says it has no openings | onboarding succeeds with verified no-openings evidence and 0 jobs; `case.json` names the empty-state text |
| `themednet` | broken careers embed; real jobs on Ashby | reference (Ashby board); any other job is fake |

Pick **fast, small** sites: prod onboards them in about 2 minutes or less, they have about 30 jobs
or fewer, and all of them sit on one or two pages. The suite is for catching regressions early,
not for covering big sites. `case.json` records prod's onboarding time (`prod_onboard_secs`, from
`job_scraper.onboard_cpc`) and the budget `max_secs`: 3 × the slower of prod's time and the
baseline's median, at least 180 s. Don't cap pages instead: a buggy scraper that stops after two
pages of a long list would then look correct.

Add a case: copy a folder, edit `case.json`, write and hand-check `reference.py` for a site with
jobs (none for a no-openings site), then `uv run python evals/run.py --truth-only --cases <name>`.
