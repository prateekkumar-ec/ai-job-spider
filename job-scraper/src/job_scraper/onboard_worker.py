"""Onboarding queue worker — a single continuous loop that drains the `onboard_cpc` queue.

The API server only QUEUES sites (writes a `queued` row). This loop is what actually onboards
them: it atomically claims the oldest queued job, runs explore+generate+verify, writes the result
back (success|failed + a sample job), then immediately picks the next. It sleeps only when the queue
is empty. One job at a time — no threads, no per-request load.

Each site runs in a child process group with a time limit (ONBOARD_TIMEOUT). A site that overruns
is killed — browser, LLM call, docker clients and all — and sent to the back of the queue; after
ONBOARD_MAX_TIMEOUTS timeouts it is marked failed. So one slow site can never stall the queue.

Restart-safe by design: all state is in Mongo. On startup it requeues any orphaned `running` job
(left behind by a previous loop that died mid-onboard), then just keeps picking up `queued` work —
so restarting the loop (or the server) loses nothing.
"""
import os
import sys
import time
import signal
import subprocess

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


def _run_with_deadline(argv, timeout, grace=60):
    # Returns the exit code, or None if the process group had to be killed for overrunning `timeout`.
    proc = subprocess.Popen(argv, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    # SIGTERM lets runner tear down its docker cage; SIGKILL then sweeps anything still alive.
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 10)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            pass
    return None


def _onboard_site(job):
    cpc_id, seed = job["cpc_id"], job["seed_url"]
    limit = config.ONBOARD_TIMEOUT
    rc = _run_with_deadline([sys.executable, "-m", "job_scraper.onboard_worker", cpc_id, seed],
                            limit)
    if rc is None:
        status = store.mark_onboard_timeout(cpc_id, seed, config.ONBOARD_MAX_TIMEOUTS,
                                            f"onboarding timed out after {limit}s")
        print(f"[onboard] {_ts()} | {cpc_id} -> TIMEOUT after {limit}s, now {status}", flush=True)
    elif rc != 0:  # the child died before closing out the job (OOM kill, signal)
        store.mark_onboard_done(cpc_id, seed, False, error=f"onboard process exited with {rc}")
        print(f"[onboard] {_ts()} | {cpc_id} -> CRASH exit {rc}", flush=True)


def loop(interval=None):
    interval = interval if interval is not None else config.ONBOARD_INTERVAL
    store._artifacts()  # warm the shared Mongo client + index once before looping
    requeued = store.requeue_stale_running()
    if requeued:
        print(f"[onboard] requeued {requeued} orphaned running job(s) from a previous run",
              flush=True)
    print(f"[onboard] queue worker started | empty-poll interval={interval}s "
          f"| per-site limit={config.ONBOARD_TIMEOUT}s", flush=True)
    while True:
        job = store.claim_next_onboard()
        if not job:
            time.sleep(interval)  # queue empty — wait, then check again
            continue
        _onboard_site(job)       # got one; loop straight back to claim the next (no sleep)


if __name__ == "__main__":  # one site, as the loop's child: python -m job_scraper.onboard_worker <cpc_id> <url>
    _process({"cpc_id": sys.argv[1], "seed_url": sys.argv[2]})
