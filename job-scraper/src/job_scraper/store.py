from datetime import datetime, timezone
from urllib.parse import urlparse
from pymongo import MongoClient, UpdateOne, ReturnDocument

from job_scraper import config

_client = None


def _now():
    return datetime.now(timezone.utc)


def db():
    global _client
    if _client is None:
        _client = MongoClient(config.MONGO_URI, tz_aware=True)
        _client.server_info()  # verify connection on startup
        print("[store] connected to MongoDB | URI:", config.MONGO_URI)
    return _client[config.MONGO_DB]


def _site_of(seed_url):
    return urlparse(seed_url or "").hostname


_artifacts_indexed = False


def _artifacts():
    global _artifacts_indexed
    coll = db().artifacts
    if not _artifacts_indexed:
        # cpc_id is the unique key now. seed_url is NO LONGER unique (two cpc_ids may scrape the
        # same site), so drop the old unique-on-seed_url index if it lingers from a prior schema.
        try:
            coll.drop_index("seed_url_1")
        except Exception:
            pass
        coll.create_index("cpc_id", unique=True)
        _artifacts_indexed = True
    return coll


_cpc_stats_indexed = False


def _exec_stats():
    # append-only executor RUN HISTORY (one doc per run) — kept OUT of `artifacts` (onboarding-only).
    # See the run-history section below for the shape and lifecycle.
    global _cpc_stats_indexed
    coll = db().cpc_stats
    if not _cpc_stats_indexed:
        coll.create_index([("run_date", 1), ("status", 1)])   # the daily due-check
        coll.create_index([("cpc_id", 1), ("started_at", -1)])  # per-cpc history, newest first
        _cpc_stats_indexed = True
    return coll


def find_artifact(handle):
    # handle is normally the cpc_id (the unique key). Fall back to an exact seed_url, then a
    # hostname (newest artifact for that host) for CLI convenience.
    return (db().artifacts.find_one({"cpc_id": handle})
            or db().artifacts.find_one({"seed_url": handle}, sort=[("updated_at", -1)])
            or db().artifacts.find_one({"site": handle}, sort=[("updated_at", -1)]))


def get_artifact(cpc_id, url=None):
    # STRICT lookup by cpc_id, optionally also matching seed_url (the consumer sends both). No
    # host fallback (that's find_artifact's CLI-only convenience).
    q = {"cpc_id": cpc_id}
    if url:
        q["seed_url"] = url
    return db().artifacts.find_one(q)


def save_explorer_input(cpc_id, seed_url, explorer_input):
    # persist a successful explore IMMEDIATELY, before generate runs — so an expensive recon is
    # never lost if generate crashes (e.g. context overflow). Does NOT touch code/status of an
    # existing artifact (status set only on first insert), so it can't clobber a working scraper.
    listing = (explorer_input or {}).get("listing") or {}
    _artifacts().update_one(
        {"cpc_id": cpc_id},
        {
            "$set": {
                "cpc_id": cpc_id,
                "seed_url": seed_url,
                "site": _site_of(seed_url),
                "explorer_input": explorer_input,
                "total_hint": listing.get("total_hint"),
                "page_size": listing.get("page_size"),
                "explored_at": _now(),
                "updated_at": _now(),
            },
            "$setOnInsert": {
                "created_at": _now(),
                "status": "explored",
            },
        },
        upsert=True,
    )


def save_artifact(
    cpc_id,
    seed_url,
    code,
    allow_hosts,
    notes="",
    model=None,
    explorer_input=None,
    status="active",
    error=None,
    tokens=None,
    sample=None,
):
    # The artifact holds ONLY onboarding/debug data: seed_url (what to scrape), code, explorer_input,
    # the onboard outcome (status = explored | active | failed) and a sample. ALL runtime data the
    # executor produces (expected vs scraped, last success, fail_count, broken, partial) lives in
    # `cpc_stats`, keyed by the same cpc_id — so a re-onboard never carries stale run stats here.
    listing = (explorer_input or {}).get("listing") or {}
    _artifacts().update_one(
        {"cpc_id": cpc_id},
        {
            "$set": {
                "cpc_id": cpc_id,
                "seed_url": seed_url,
                "site": _site_of(seed_url),
                "code": code,
                "allow_hosts": allow_hosts,
                "notes": notes,
                "explorer_input": explorer_input,
                "total_hint": listing.get("total_hint"),
                "page_size": listing.get("page_size"),
                "sample_job": sample,
                "tokens": tokens,
                "model": model or config.OPENAI_MODEL,
                "status": status,                 # onboarding outcome: explored | active | failed
                "error": error,
                "updated_at": _now(),
            },
            "$setOnInsert": {"created_at": _now()},
        },
        upsert=True,
    )
    # NOTE: we do NOT touch cpc_stats here — it is an append-only RUN HISTORY (one doc per run),
    # kept across re-onboards so the per-day/per-run record is never lost.


def mark_onboard_failed(cpc_id, error):
    # Onboarding FAILED before producing code (explorer blocked/aborted), so there's no save_artifact
    # to run. Reflect the failure on the EXISTING artifact: it must not keep reading as a working
    # scraper from a previous successful run. Keeps code/explorer_input (useful for debugging the
    # failure) but flips status and clears the success sample. Run history (cpc_stats) is left intact.
    _artifacts().update_one(
        {"cpc_id": cpc_id},
        {"$set": {"status": "failed", "error": error,
                  "sample_job": None, "updated_at": _now()}},
    )


def active_artifacts():
    # every successfully-onboarded scraper.
    return list(db().artifacts.find({"status": "active"}))


def due_artifacts():
    # what the exec loop runs THIS cycle: active scrapers with NO run today that is in-progress or
    # already finished. A cpc is "busy/done" for today if it has a cpc_stats doc dated today with
    # status running|ok|partial|failed; an 'aborted' (crash-orphaned) run does NOT count, so a
    # scraper interrupted by a restart becomes due again and is re-picked. One run per UTC day.
    busy = {d["cpc_id"] for d in _exec_stats().find(
        {"run_date": _today(), "status": {"$in": ["running", "success", "partial", "failed"]}},
        {"cpc_id": 1})}
    return [a for a in db().artifacts.find({"status": "active"}) if a.get("cpc_id") not in busy]


# --- onboarding job tracking (for the API server) ----------------------------------------------
# A small collection keyed by cpc_id that records the LIFECYCLE of an onboard request
# (queued -> running -> success|failed) so the API can answer "is it onboarded yet?" without blocking.
# Kept separate from `artifacts` so it never interferes with the exec loop's active-artifact query;
# the actual scraper code/status still lives on the artifact.
_onboard_indexed = False


def _onboard_jobs():
    # Identity here is the cpc_id: a cpc has exactly ONE onboard record. Re-onboarding with a
    # different url overwrites that record in place (see queue_onboard) instead of adding a second,
    # so a cpc never accumulates multiple lifecycle rows. The unique cpc_id index enforces that and
    # makes the queue_onboard upsert race-safe.
    global _onboard_indexed
    coll = db().onboard_cpc
    if not _onboard_indexed:
        coll.create_index("cpc_id", unique=True)
        _onboard_indexed = True
    return coll


def queue_onboard(cpc_id, seed_url):
    # A cpc has ONE onboard record. If it already has one for THIS SAME url — queued, running,
    # success, OR failed — we never onboard it again; we just report its existing status. If a
    # DIFFERENT url arrives (a re-onboard), we overwrite that single record in place and reset its
    # lifecycle to queued, so the cpc never ends up with two rows. Returns (status, newly_queued).
    coll = _onboard_jobs()
    existing = coll.find_one({"cpc_id": cpc_id})
    if existing and existing.get("seed_url") == seed_url:
        return existing["status"], False
    # new cpc, or same cpc with a different url → (re)queue the single record for this cpc. upsert on
    # the unique cpc_id key is race-safe: concurrent /onboard for the same cpc can't create two rows.
    coll.update_one(
        {"cpc_id": cpc_id},
        {"$set": {"seed_url": seed_url, "status": "queued", "queued_at": _now(),
                  "started_at": None, "finished_at": None, "error": None, "timeouts": 0}},
        upsert=True,
    )
    return "queued", True


def claim_next_onboard():
    # Atomically grab the OLDEST queued job and flip it to running, so the worker loop never
    # double-processes one (safe even if two loops run). Returns the claimed job, or None if the
    # queue is empty.
    return _onboard_jobs().find_one_and_update(
        {"status": "queued"},
        {"$set": {"status": "running", "started_at": _now()}},
        sort=[("queued_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


def requeue_stale_running():
    # A 'running' job at loop startup is ORPHANED — its previous worker died mid-onboard (restart/
    # crash) and nothing will ever finish it. Put it back to 'queued' so the loop picks it up again.
    # Safe because the loop is the only thing that sets 'running', and it has just (re)started.
    res = _onboard_jobs().update_many(
        {"status": "running"}, {"$set": {"status": "queued", "started_at": None}})
    return res.modified_count


def mark_onboard_done(cpc_id, seed_url, ok, error=None):
    # `ok` only decides the terminal status — it is NOT stored (status is the source of truth, and
    # the verify sample already lives on the artifact as sample_job). Filters on seed_url too so a
    # slow onboard that finishes AFTER a re-onboard reset the record to a new url no-ops instead of
    # clobbering the newer queued entry.
    _onboard_jobs().update_one(
        {"cpc_id": cpc_id, "seed_url": seed_url},
        {"$set": {"status": "success" if ok else "failed", "error": error, "finished_at": _now()}},
    )


def mark_onboard_timeout(cpc_id, seed_url, max_timeouts, error):
    # A site that ran out of time goes to the BACK of the queue (fresh queued_at) so the rest of the
    # queue moves on; once it has timed out max_timeouts times it is failed instead of retried again.
    # Returns the new status, or None if the record was re-onboarded to another url meanwhile.
    coll = _onboard_jobs()
    doc = coll.find_one_and_update(
        {"cpc_id": cpc_id, "seed_url": seed_url},
        {"$inc": {"timeouts": 1}, "$set": {"error": error}},
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        return None
    if doc["timeouts"] >= max_timeouts:
        coll.update_one({"_id": doc["_id"]},
                        {"$set": {"status": "failed", "finished_at": _now()}})
        return "failed"
    coll.update_one({"_id": doc["_id"]},
                    {"$set": {"status": "queued", "queued_at": _now(), "started_at": None}})
    return "queued"


def onboard_status(cpc_id, url=None):
    q = {"cpc_id": cpc_id}
    if url:
        q["seed_url"] = url
    return _onboard_jobs().find_one(q, {"_id": 0})


# --- executor run history ----------------------------------------------------------------------
# `cpc_stats` is an APPEND-ONLY run log: EVERY run of a scraper (daily by the executor, or a manual
# `run`) inserts ONE doc — its date, status, and how many jobs were expected vs scraped. Nothing is
# overwritten or deleted, so the full per-run history per cpc_id is kept. Lifecycle of one doc:
#   start_run() inserts status="running"  ->  finish_run() flips it to success|partial|failed.
# A run left "running" by a crashed executor is marked "aborted" on the next startup
# (abort_stale_runs), which makes that cpc due again so it is re-picked (see due_artifacts).
def _today():
    return _now().replace(hour=0, minute=0, second=0, microsecond=0)


def _elapsed(start, end):
    try:
        return round((end - start).total_seconds(), 1)
    except Exception:
        return None


def _hms(seconds):
    # readable H:MM:SS (e.g. 0:02:13, 1:05:30) for the numeric duration_seconds; None if unknown.
    if seconds is None:
        return None
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}"


def start_run(cpc_id, seed_url):
    # open a new run record; returns its _id so update_run/finish_run can update & close it.
    return _exec_stats().insert_one({
        "cpc_id": cpc_id,
        "seed_url": seed_url,
        "site": _site_of(seed_url),
        "run_date": _today(),
        "status": "running",
        "pages": 0,             # batches yielded so far (live)
        "scraped": 0,           # good jobs saved so far (live)
        "expected": None,
        "pct": None,
        "partial": None,
        "error": None,
        "started_at": _now(),
        "last_batch_at": None,  # bumped on every yielded batch — shows the run is making progress
        "finished_at": None,
        "duration_seconds": None,  # set at finish: total wall-clock time (numeric, for sorting)
        "duration": None,          # set at finish: same time as readable H:MM:SS
        "created_at": _now(),
    }).inserted_id


def update_run(run_id, scraped, pages=None, expected=None):
    # live progress, called per yielded batch: how many jobs saved so far + when the last batch
    # landed, so an in-flight run's doc reflects what it is doing right now (not just at the end).
    upd = {"scraped": scraped, "last_batch_at": _now()}
    if pages is not None:
        upd["pages"] = pages
    if expected:
        upd["expected"] = expected
    _exec_stats().update_one({"_id": run_id}, {"$set": upd})


def finish_run(run_id, ok, scraped=0, expected=0, error=None, threshold=0.8, force_partial=False,
               reason=None):
    pct = (scraped / expected) if (ok and expected) else None
    partial = bool(ok and (force_partial or (expected and pct is not None and pct < threshold)))
    status = ("partial" if partial else "success") if ok else "failed"
    finished = _now()
    doc = _exec_stats().find_one({"_id": run_id}, {"started_at": 1})  # for the run's total time
    secs = _elapsed((doc or {}).get("started_at"), finished)
    _exec_stats().update_one(
        {"_id": run_id},
        {"$set": {"status": status, "scraped": scraped,
                  "expected": expected or None, "pct": pct, "partial": partial,
                  "error": error, "reason": reason, "finished_at": finished,
                  "duration_seconds": secs,     # numeric — for sorting/aggregating
                  "duration": _hms(secs)}},     # H:MM:SS — for reading
    )
    return pct, partial, status


def abort_stale_runs():
    # on executor startup, any run still "running" is orphaned (its executor died mid-run). Mark it
    # "aborted" — that frees its cpc to be picked again today (aborted is NOT a terminal outcome).
    res = _exec_stats().update_many(
        {"status": "running"}, {"$set": {"status": "aborted", "finished_at": _now()}})
    return res.modified_count


def runs(cpc_id, limit=30):
    # the run history for one cpc, newest first.
    return list(_exec_stats().find({"cpc_id": cpc_id}, {"_id": 0})
                .sort("started_at", -1).limit(limit))


def latest_run(cpc_id):
    return next(iter(runs(cpc_id, 1)), None)


def latest_finished_run(cpc_id):
    # The newest run that has actually FINISHED (so /jobs never switches to a half-saved, still-
    # running run). Keeps started_at — the lower bound for "jobs saved by this run" (every save in
    # a run is stamped updated_at > the run's started_at) — and finished_at, for the freshness check.
    # _id is stringified to `id` so the doc is JSON-serializable when returned in the /jobs response.
    doc = _exec_stats().find_one(
        {"cpc_id": cpc_id, "finished_at": {"$ne": None}},
        {"_id": 1, "started_at": 1, "finished_at": 1, "status": 1, "scraped": 1, "reason": 1},
        sort=[("started_at", -1)],
    )
    if doc and "_id" in doc:
        doc["id"] = str(doc.pop("_id"))
    return doc


_jobs_indexed = False


def _jobs():
    global _jobs_indexed
    coll = db().jobs
    if not _jobs_indexed:
        coll.create_index("job_ref", unique=True)
        coll.create_index([("cpc_id", 1), ("_id", 1)])  # paginated fetch-by-cpc (_id cursor)
        _jobs_indexed = True
    return coll


def save_records(records):
    # job_ref is the SOLE dedup key — upsert every record on it (no content_hash compare). A job
    # seen again just overwrites its fields with the latest scrape.
    if not records:
        return 0
    now = _now()
    ops = [
        UpdateOne(
            {"job_ref": r["job_ref"]},
            {"$set": {**r, "updated_at": now}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        for r in records
    ]
    res = _jobs().bulk_write(ops, ordered=False)
    return res.upserted_count + res.modified_count


def _jobs_filter(cpc_id, since=None):
    # Jobs for this cpc, optionally restricted to those SAVED IN THE LATEST RUN: every save stamps
    # updated_at, so jobs the latest run re-saw have updated_at >= that run's started_at, while jobs
    # that dropped off the page keep an older updated_at and are excluded. `since` = the run's
    # started_at (from latest_finished_run); None means "no run filter" (all jobs for the cpc).
    f = {"cpc_id": cpc_id}
    if since is not None:
        f["updated_at"] = {"$gte": since}
    return f


def jobs_count(cpc_id, since=None):
    return _jobs().count_documents(_jobs_filter(cpc_id, since))


def jobs_page(cpc_id, limit=50, offset=0, since=None):
    # Offset pagination: skip `offset` then return up to `limit` jobs for this cpc_id, ordered by
    # _id (stable, indexed). `raw` (the unprocessed scraped row) is excluded to keep the payload
    # lean. has_more / next_offset are derived by the caller from jobs_count. `since` scopes to the
    # latest run's jobs (see _jobs_filter).
    docs = list(_jobs().find(_jobs_filter(cpc_id, since), {"raw": 0})
                .sort("_id", 1).skip(max(0, offset)).limit(limit))
    for d in docs:
        d["id"] = str(d.pop("_id"))         # expose _id as a string `id`
    return docs
