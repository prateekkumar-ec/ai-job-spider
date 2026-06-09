import os
import time
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from job_scraper.runner import run_scraper
from job_scraper.normalize import normalize
from job_scraper import store

THRESHOLD = float(os.environ.get("SUCCESS_THRESHOLD", "0.8"))
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "300"))
HARD_CAP = int(os.environ.get("HARD_CAP", "1800"))


def site_of(url):
    return urlparse(url).hostname


def run_once(art):
    cpc_id = art["cpc_id"]                         # the identity/dedup key for this scraper
    seed_url = art["seed_url"]
    site = art.get("site") or site_of(seed_url)  # hostname, for display only
    listing = (art.get("explorer_input") or {}).get("listing") or {}
    expected = art.get("total_hint") or listing.get("total_hint") or 0
    saved = {"n": 0}
    prog = {"pages": 0, "rows": 0, "good": 0, "dropped": 0}
    run_id = store.start_run(cpc_id, seed_url)  # open this run's history doc (status="running")

    def on_page(batch):
        prog["pages"] += 1
        prog["rows"] += len(batch)
        good, dropped = normalize(batch, cpc_id)  # job_ref namespaced on cpc_id; drops bad rows
        prog["good"] += len(good)
        prog["dropped"] += dropped
        saved["n"] += store.save_records(good)  # only GOOD records reach Mongo
        store.update_run(run_id, prog["good"], pages=prog["pages"], expected=expected)  # live progress
        pct = f"{prog['good'] / expected * 100:.0f}%" if expected else "?%"
        print(f"  [{site}] batch {prog['pages']} | good {prog['good']}/{expected or '?'} [{pct}] "
              f"dropped={prog['dropped']} saved={saved['n']}")

    try:
        res = run_scraper(art["code"], art["allow_hosts"], on_page=on_page,
                          idle_timeout=IDLE_TIMEOUT, hard_cap=HARD_CAP)
    except Exception as e:  # close the run no matter what, so it never stays stuck "running"
        store.finish_run(run_id, ok=bool(prog["good"]), scraped=prog["good"], expected=expected,
                         error=f"run crashed: {type(e).__name__}: {e}",
                         threshold=THRESHOLD, force_partial=True)
        return {"site": site, "cpc_id": cpc_id, "ok": bool(prog["good"]),
                "error": f"{type(e).__name__}: {e}", "good": prog["good"], "saved": saved["n"]}

    # Got records (good>0) = success; a MID-STREAM crash still saved every batch already yielded, so
    # it counts as a PARTIAL success (force_partial). good==0 = a failed run. Either way it is ONE
    # finished run in the history — today is done for this cpc; a failed run just retries tomorrow.
    ok = prog["good"] > 0
    incomplete = (not res["ok"]) or (not res.get("complete", True))
    error = (res["error"] if not res["ok"]
             else (None if ok else
                   f"0 valid records ({prog['dropped']} dropped — missing title/description)"))
    pct, partial, status = store.finish_run(run_id, ok, scraped=prog["good"], expected=expected,
                                            error=error, threshold=THRESHOLD,
                                            force_partial=incomplete)
    return {"site": site, "cpc_id": cpc_id, "run_id": str(run_id), "status": status, "ok": ok,
            "pages": res["pages"], "rows": prog["rows"], "good": prog["good"],
            "dropped": prog["dropped"], "saved": saved["n"], "expected": expected,
            "pct": round(pct, 3) if pct is not None else None, "partial": partial,
            "killed": res["killed"], "error": error}


def _ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _safe_run_once(art):
    # run_once already turns scraper failures into result dicts; this guards the THREAD against an
    # unexpected store/normalize error so one bad artifact can't take down the whole pool.
    try:
        return run_once(art)
    except Exception as e:
        return {"site": art.get("site") or site_of(art.get("seed_url", "")),
                "ok": False, "error": f"run_once crashed: {type(e).__name__}: {e}"}


def loop(interval=3600, workers=None):
    # Runs each active scraper ONCE PER UTC DAY: every cycle it picks only the artifacts not yet
    # run today (store.due_artifacts) and runs them; once a cpc has a finished run for today it's
    # skipped until tomorrow. `interval` is just how often we wake to check for due/new ones.
    # Each run_once spawns a Docker container pinned to cpus="2", so concurrency is bounded by
    # `workers` (≈ 2*workers CPU-cores of Docker load). run_scraper is subprocess/IO-bound (the GIL
    # is released while it waits), so threads give real parallelism.
    workers = workers if workers is not None else int(os.environ.get("EXEC_WORKERS", "5"))
    store._artifacts()  # warm the shared Mongo client + index ONCE, before any thread (no init race)
    aborted = store.abort_stale_runs()  # a run left 'running' by a crashed executor → 'aborted'…
    if aborted:                         # …so its cpc is due again and gets re-picked today
        print(f"[exec] marked {aborted} orphaned run(s) aborted (will be re-picked today)", flush=True)
    print(f"[exec] loop started | interval={interval}s | workers={workers}", flush=True)
    cycle = 0
    while True:
        cycle += 1
        arts = store.due_artifacts()  # active scrapers with no in-progress/finished run today
        n = len(arts)
        print(f"\n[exec] {_ts()} | cycle {cycle} | {n} due artifact(s) today | {workers} workers",
              flush=True)
        if not arts:
            print("[exec] nothing due — all active scrapers already ran today (or none onboarded).",
                  flush=True)
        elif workers <= 1:  # sequential
            for i, art in enumerate(arts, 1):
                site = art.get("site") or site_of(art.get("seed_url", ""))
                print(f"[exec] ({i}/{n}) running {site} | {art.get('seed_url')}", flush=True)
                print(_safe_run_once(art), flush=True)
        else:               # bounded thread pool — run_scraper waits on its container, GIL released
            done = 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(_safe_run_once, art): art for art in arts}
                for fut in as_completed(futs):
                    done += 1
                    art = futs[fut]
                    site = art.get("site") or site_of(art.get("seed_url", ""))
                    print(f"[exec] ({done}/{n}) done {site} | {fut.result()}", flush=True)
        print(f"[exec] {_ts()} | cycle {cycle} done — sleeping {interval}s until next check",
              flush=True)
        time.sleep(interval)
