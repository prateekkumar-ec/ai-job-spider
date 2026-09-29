# Replay regression suite (Tier 2)

Goal: a working site must keep working after we change shared code. Unit tests (`tests/unit`) pin
individual helpers; this suite pins **whole working scrapers end-to-end** against frozen, real
network responses.

## How it works

Each site lives in `sites/<name>/`:

| file | what it is | how it's made |
|------|------------|---------------|
| `scraper.py`   | the exact working scraper code, frozen | copied from the active artifact |
| `meta.json`    | `cpc_id`, `seed_url`, source notes | hand-written |
| `cassette.json`| every `(method, url) -> response` that run fetched | recorded once, online |
| `snapshot.json`| the normalized jobs that run produced | recorded once, online (the golden) |

A replay run re-executes the **frozen** `scraper.py` against the **frozen** `cassette.json` — no
network — through the **real** `sandbox/utility.py` and `src/job_scraper/normalize.py`. The input
never changes, so the output is deterministic: any diff vs `snapshot.json` means a change to shared
code (utility's `js_objects`, normalize's rules, the hitweb contract) altered a site that already
worked. That's the regression the test turns red on.

## Run it (offline, fast, CI-safe)

Not part of the default `pytest` (which is scoped to `tests/unit`). Run explicitly:

```
uv run pytest tests/replay
```

A site is only tested once it has been recorded; a scaffolded-but-unrecorded site is skipped.

## Add / refresh a site (online, once)

1. Create `sites/<name>/scraper.py` (the frozen working code) and `meta.json`.
2. Record the cassette + golden from the live site:

   ```
   uv run python tests/replay/record.py <name>
   ```

   This writes `cassette.json` + `snapshot.json`. Commit all four files.

Re-run `record.py` only when the site genuinely changed AND you've confirmed the new output is
correct — it overwrites the golden.

## Status

- `vulcan` — scaffolded (scraper.py + meta.json). **Not yet recorded** — run `record.py vulcan`
  once (online) to capture its cassette + snapshot.
- `themednet` — recorded (7 responses, 6 jobs). Jobs live on Mednet's Ashby board, not the careers
  page: the page's own JavaScript fails to start (its Next.js runtime file returns 404), so the Ashby
  embed never loads. Exercises `utility.jobposting` (JSON-LD) and JSON embedded in board HTML. Details
  in `sites/themednet/meta.json`.
