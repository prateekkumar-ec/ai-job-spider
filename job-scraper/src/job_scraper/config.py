"""Single source of configuration for the whole app.

This module loads `.env` exactly ONCE (on first import) and exposes every tunable as a typed
constant. Other modules import their values FROM HERE — they must not read `os.environ` directly.
That keeps all settings in one place and means the environment is parsed once, consistently.

  from job_scraper import config
  client = MongoClient(config.MONGO_URI)

Real environment variables still take precedence over `.env` (that's how `load_dotenv` works), so
prod can override anything without touching the file.
"""
import os

from dotenv import load_dotenv

load_dotenv()  # read .env into the process environment once; real env vars win over .env


def _bool(name, default):
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(name, default):
    v = os.environ.get(name)
    return int(v) if v not in (None, "") else default


def _float(name, default):
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


def _str(name, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


# --- OpenAI ---
OPENAI_API_KEY = _str("OPENAI_API_KEY")            # passed explicitly to OpenAI(); None -> client errors
OPENAI_MODEL = _str("OPENAI_MODEL", "gpt-5.4-mini")  # fallback for both stages below
# the two AI stages can run different models; each falls back to OPENAI_MODEL if unset.
EXPLORER_MODEL = _str("EXPLORER_MODEL") or OPENAI_MODEL    # browser recon agent (tool-calling loop)
GENERATOR_MODEL = _str("GENERATOR_MODEL") or OPENAI_MODEL  # scraper code generator
# reasoning-model effort. these are reasoning models (gpt-5.x / o-series): they reject `temperature`
# and instead take `reasoning_effort` — keep it low so a 40-step loop doesn't burn reasoning tokens.
REASONING_EFFORT = _str("REASONING_EFFORT", "low")
# ask the model for a reasoning SUMMARY and print it — those are extra output tokens (more cost), so
# turn it on only in local dev to watch the generator think; leave OFF in prod.
SHOW_REASONING = _bool("SHOW_LLM_REASONING", False)

# --- MongoDB ---
MONGO_URI = _str("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = _str("MONGO_DB", "job_scraper")

# --- Sandbox / runner (browserless execution) ---
SANDBOX_IMAGE = _str("SANDBOX_IMAGE", "job-scraper-sandbox:latest")
USE_PROXIES = _bool("USE_PROXIES", False)          # rotating egress proxies that hide our IP
PROXIES = _str("PROXIES", "") or ""                # comma-separated list; else loaded from PROXIES_FILE
PROXIES_FILE = _str("PROXIES_FILE", "proxies.txt")

# --- Executor (daily scrape loop) ---
EXEC_WORKERS = _int("EXEC_WORKERS", 5)             # concurrent scrapers per cycle; --workers overrides
EXEC_INTERVAL = _int("EXEC_INTERVAL", 3600)        # seconds between due-checks (each cpc runs ≤1/day)
SUCCESS_THRESHOLD = _float("SUCCESS_THRESHOLD", 0.8)
IDLE_TIMEOUT = _int("IDLE_TIMEOUT", 300)
HARD_CAP = _int("HARD_CAP", 1800)

# /jobs only serves a cpc's jobs if its latest run finished within this window — otherwise the cpc
# has stopped executing and we return 0 (stale). 48h, not 24h: runs are once/UTC-day and the gap
# drifts past 24h, so 48h tolerates one late/missed day while still flagging a genuinely dead cpc.
JOBS_FRESHNESS_HOURS = _int("JOBS_FRESHNESS_HOURS", 48)

# --- Onboard worker (queue drainer) ---
ONBOARD_INTERVAL = _int("ONBOARD_INTERVAL", 30)    # seconds to wait when the queue is empty
ONBOARD_TIMEOUT = _int("ONBOARD_TIMEOUT", 1800)    # max seconds one site may take before it is killed
ONBOARD_MAX_TIMEOUTS = _int("ONBOARD_MAX_TIMEOUTS", 2)  # timeouts before a site is failed, not requeued

# --- Explorer / recon (AI generation: browser + logging) ---
HEADLESS = _bool("HEADLESS", True)
SLOWMO = _int("SLOWMO", 0)
LOG_NET = _bool("LOG_NET", True)                   # log network traffic during exploration
DUMP = _bool("DUMP", True)                         # echo the full content fed to the LLM per tool call
