# Overkill — autonomous AI scraper (demo)

One seed URL in. A self-maintaining scraper out. The model writes bespoke code
per site; a fixed safety cage runs it. No config schema, no human after the seed.

## Flow

```
seed url
  → recon (Playwright records + filters JSON network traffic, cookies, headers)
  → generator (OpenAI agent: write code → run live in cage → inspect → revise → finalize)
  → store (Mongo: artifact = code + allow_hosts + seed_url + status)
  → executor (forever: run artifact in cage → normalize → canonical → Mongo)
  → repeated failures → mark broken → auto re-recon + regenerate (self-healing)
```

The artifact is **code**, not a recipe — it can be httpx, Playwright, or a hybrid;
whatever returned data during generation.

## Safety (the trusted static core — no compromise)

Generated code only ever does: fetch the target → print JSON. It runs in a Docker cage:

- **No secrets, no DB.** The container has no Mongo URI, no API keys. The host
  normalizes and writes to Mongo *outside* the cage. Blast radius = "can fetch + print".
- **Fail-closed egress allowlist.** Scraper container is on an `--internal` Docker
  network (no internet). Its only route out is an allowlist proxy that permits the
  target domain only. Any other host → connection dies. Blocks exfil and SSRF.
- **Locked down:** non-root, `--cap-drop=ALL`, `no-new-privileges`, read-only root,
  tmpfs only, memory/CPU/pids caps, wall-clock kill.

## Setup

```
pip install -r requirements.txt
playwright install chromium          # for local recon
docker build -t ok-sandbox:latest ok/sandbox
cp .env.example .env                 # add OPENAI_API_KEY, MONGO_URI
```

## Use

```
python -m ok.cli recon   https://site.com/careers      # inspect captured endpoints
python -m ok.cli onboard https://site.com/careers      # recon + generate + store
python -m ok.cli run     site.com                       # run one artifact once
python -m ok.cli exec    --interval 900                 # forever loop + self-heal
```
