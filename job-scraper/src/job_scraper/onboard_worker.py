"""Onboarding queue worker — a single continuous loop that drains the `onboard_cpc` queue.

The API server only QUEUES sites (writes a `queued` row). This loop is what actually onboards
them: it atomically claims the oldest queued job, runs explore+generate+verify, writes the result
back (success|failed + a sample job), then immediately picks the next. It sleeps only when the queue
is empty. One job at a time — no threads, no per-request load.

Restart-safe by design: all state is in Mongo. On startup it requeues any orphaned `running` job
(left behind by a previous loop that died mid-onboard), then just keeps picking up `queued` work —
so restarting the loop (or the server) loses nothing.
"""
import time

from job_scraper import store, config
from job_scraper.cli import _onboard  # explore -> generate -> save_artifact (needs Playwright+Docker)


def _ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _process(job):
    cpc_id, seed = job["cpc_id"], job["seed_url"]
    print(f"[onboard] {_ts()} | picked {cpc_id} | {seed}", flush=True)
    try:
        res = _onboard(seed, cpc_id=cpc_id)
        ok = bool(res.get("ok"))
        art = store.find_artifact(cpc_id) or {}
        error = None if ok else (res.get("blocked") or art.get("error")
                                 or "onboarding produced no working scraper")
        store.mark_onboard_done(cpc_id, seed, ok, error=error)
        print(f"[onboard] {_ts()} | {cpc_id} -> {'OK' if ok else 'FAILED'}"
              f"{'' if ok else ' (' + str(error)[:120] + ')'}", flush=True)
    except Exception as e:  # a crash here must still close out the job, not wedge the queue
        store.mark_onboard_done(cpc_id, seed, False, error=f"{type(e).__name__}: {e}")
        print(f"[onboard] {_ts()} | {cpc_id} -> CRASH {type(e).__name__}: {e}", flush=True)


def loop(interval=None):
    interval = interval if interval is not None else config.ONBOARD_INTERVAL
    store._artifacts()  # warm the shared Mongo client + index once before looping
    requeued = store.requeue_stale_running()
    if requeued:
        print(f"[onboard] requeued {requeued} orphaned running job(s) from a previous run",
              flush=True)
    print(f"[onboard] queue worker started | empty-poll interval={interval}s", flush=True)
    while True:
        job = store.claim_next_onboard()
        if not job:
            time.sleep(interval)  # queue empty — wait, then check again
            continue
        _process(job)            # got one; loop straight back to claim the next (no sleep)
