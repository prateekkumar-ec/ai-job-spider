"""HTTP API that lets an external platform onboard sites for scraping.

Two endpoints for now (the actual onboarding is done by a separate worker loop — see
`job-scraper onboard-worker`):
  POST /onboard            -> QUEUE a site in Mongo and return INSTANTLY (no work happens here)
  GET  /jobs               -> the cpc's onboarding STATE + its scraped jobs (page-paginated,
                              +run stats on page 0). This is the single endpoint the consumer polls.

This server does NO heavy work: it just writes a `queued` row. The onboarding loop (a separate
long-running process) claims queued rows one at a time, runs explore+generate+verify, and writes
the result back. Because all state lives in Mongo, restarting either the server OR the loop is
harmless — the loop simply resumes picking up whatever is still queued. (So this box does NOT
need Playwright/Docker; only the worker box does.)
"""
from urllib.parse import urlparse
from datetime import datetime, timezone, timedelta

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, field_validator

from job_scraper import config  # noqa: F401  -- importing config loads .env once (uvicorn --workers>1
#                                  imports this module in fresh subprocesses that skip cli.py)
from job_scraper import store
from job_scraper.no_openings import CHANGED_REASON, listing_no_openings

app = FastAPI(title="job-scraper", summary="Onboard sites for autonomous job scraping")


class OnboardRequest(BaseModel):
    cpc_id: str       # the platform's unique id for this career-page config — our primary key
    url: str          # the URL to scrape (stored internally as seed_url)

    @field_validator("cpc_id", mode="before")
    @classmethod
    def _coerce_cpc_id_to_str(cls, v):
        # The platform sends cpc_id as its raw integer primary key, but this service treats
        # cpc_id as a string everywhere (the str-typed unique index, .strip() below, and the
        # /jobs lookup all assume str). Cast the integer case to str so onboarding stores the
        # same string identity that /jobs polls with. Anything else (str/None/...) falls through
        # to normal validation, so a missing cpc_id still fails as required rather than becoming
        # the string "None". bool is excluded so a stray True/False is rejected, not stringified.
        return str(v) if isinstance(v, int) and not isinstance(v, bool) else v


def _valid_url(url):
    p = urlparse(url)
    return p.scheme in ("http", "https") and bool(p.netloc)


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/onboard")
def onboard(req: OnboardRequest):
    """Queue a site for onboarding and return immediately. The worker loop does the actual work."""
    cpc_id = req.cpc_id.strip()
    url = req.url.strip()
    if not cpc_id:
        raise HTTPException(status_code=400, detail="cpc_id is required")
    if not _valid_url(url):
        raise HTTPException(status_code=400, detail="url must be a valid http(s) URL")
    status, queued = store.queue_onboard(cpc_id, url)  # stored as seed_url internally
    if not queued:
        # This (cpc_id, url) pair was already onboarded — we never onboard the same pair twice.
        # Report its current status; poll /jobs for details.
        return {"cpc_id": cpc_id, "url": url, "queued": False, "status": status,
                "detail": "this cpc_id + url has already been onboarded; poll /jobs for its status"}
    return {"cpc_id": cpc_id, "url": url, "queued": True, "status": "queued"}


MAX_LIMIT = 200


def _status_block(ob, art):
    """The onboarding PHASE for a cpc + the fields that matter for it — pure logic, no DB/jobs, so
    the endpoint stays readable. Phase is the onboard request's status (queued|running|success|
    failed); falls back to the artifact for manual/CLI onboards that never went through the queue.

      queued   -> + queued_at
      running  -> + queued_at, started_at
      failed   -> + finished_at, error
      success  -> + finished_at   (the endpoint then attaches sample/stats/jobs)
    """
    status = (ob or {}).get("status") or {
        "active": "success", "failed": "failed", "explored": "running",
    }.get((art or {}).get("status"), "running")
    finished_at = (ob or {}).get("finished_at") or (art or {}).get("updated_at")

    if status == "queued":
        return {"status": "queued", "message": "Onboarding is queued, waiting for a worker.",
                "queued_at": (ob or {}).get("queued_at")}
    if status == "running":
        return {"status": "running", "message": "Onboarding is in progress.",
                "queued_at": (ob or {}).get("queued_at"), "started_at": (ob or {}).get("started_at")}
    if status == "failed":
        return {"status": "failed", "message": "Onboarding failed — re-onboard this cpc.",
                "finished_at": finished_at,
                "error": (art or {}).get("error") or (ob or {}).get("error")}
    return {"status": "success", "finished_at": finished_at}  # endpoint adds sample/stats/jobs


@app.get("/jobs")
def jobs(cpc_id: str, url: str, limit: int = 50, page: int = 0):
    """The ONE endpoint the consumer polls — reports onboarding `status` AND serves jobs. Identified
    by BOTH `cpc_id` and `url` (the pair used to onboard). 404 only when the cpc is completely
    unknown. queued/running/failed return just the status block; on `success` the response also
    carries the verify `job_sample`, run `stats`, and the jobs as pages (page 0, 1, 2, …; page 0
    only for sample/stats). When success but 0 jobs, the executor simply hasn't scraped this cpc yet.
    """
    cpc_id, url = cpc_id.strip(), url.strip()
    art = store.get_artifact(cpc_id, url)   # matched by cpc_id AND url (the onboarding outcome)
    ob = store.onboard_status(cpc_id, url)  # the onboard-request lifecycle (queue)
    if not art and not ob:
        raise HTTPException(status_code=404,
                            detail=f"no onboarding found for cpc_id '{cpc_id}' with url '{url}'")

    resp = {"cpc_id": cpc_id, "url": (art or ob or {}).get("seed_url") or url,
            "site": (art or {}).get("site"), **_status_block(ob, art)}
    if resp["status"] != "success":
        return resp                          # queued | running | failed → just the status block

    # SUCCESS → serve ONLY the latest run's jobs, and only if that run is recent.
    # We scope to the latest FINISHED run (never a half-saved in-progress one) and return the jobs it
    # saw — every save stamps updated_at, so jobs the run re-saw have updated_at >= its started_at,
    # while jobs that dropped off the page keep an older updated_at and fall out. If the latest run is
    # older than JOBS_FRESHNESS_HOURS the cpc has stopped executing → serve 0 (don't ship stale jobs).
    limit = max(1, min(limit, MAX_LIMIT))    # clamp so a client can't ask for everything at once
    page = max(0, page)                      # 0-indexed page number
    latest = store.latest_finished_run(cpc_id)
    now = datetime.now(timezone.utc)
    fresh_cutoff = now - timedelta(hours=config.JOBS_FRESHNESS_HOURS)

    if not latest:                           # onboarded ok, but the executor hasn't run it yet
        resp["message"] = ("Onboarding succeeded, but no jobs have been scraped yet — the executor "
                           "may not have run this cpc yet. Check back shortly.")
        if page == 0:
            resp["job_sample"] = (art or {}).get("sample_job")
        resp.update({"total": 0, "count": 0, "limit": limit, "page": page,
                     "total_pages": 0, "has_more": False, "jobs": []})
        return resp

    finished_at = latest.get("finished_at")
    if not finished_at or finished_at < fresh_cutoff:
        # latest run is stale → the cpc has stopped running; do not serve its (now stale) jobs
        resp["message"] = (f"No recent run — the cpc's latest run finished "
                           f"{('at ' + finished_at.isoformat()) if finished_at else 'unknown'}, "
                           f"older than {config.JOBS_FRESHNESS_HOURS}h. Returning no jobs.")
        if page == 0:
            resp["stats"] = latest
        resp.update({"total": 0, "count": 0, "limit": limit, "page": page,
                     "total_pages": 0, "has_more": False, "jobs": [], "stale": True})
        return resp

    since = latest.get("started_at")         # lower bound: jobs saved by THIS (latest) run
    total = store.jobs_count(cpc_id, since=since)
    items = store.jobs_page(cpc_id, limit, page * limit, since=since)
    total_pages = (total + limit - 1) // limit if total else 0
    has_more = (page + 1) < total_pages
    if total:
        resp["message"] = f"{total} job(s) available."
    elif listing_no_openings(art) and latest.get("status") == "success":
        resp["message"] = "The careers page states it has no openings."
    elif latest.get("reason") == CHANGED_REASON:
        resp["message"] = ("The careers page no longer states it has no openings; the site needs "
                           "onboarding again to collect its jobs.")
    else:
        resp["message"] = "The latest run scraped no jobs for this cpc."
    if page == 0:                            # page 0 only
        if total == 0:                       # latest run had 0 jobs → show the verify sample preview
            resp["job_sample"] = (art or {}).get("sample_job")
        resp["stats"] = latest               # the latest run is enough
    resp.update({
        "total": total,                      # jobs from the latest run for this cpc
        "count": len(items),                 # jobs in THIS page
        "limit": limit,                      # page size
        "page": page,                        # current page (0-indexed)
        "total_pages": total_pages,
        "has_more": has_more,                # more pages after this one (request page+1)
        "jobs": items,
    })
    return resp
