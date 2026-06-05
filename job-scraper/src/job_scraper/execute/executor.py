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
    seed_url = art["seed_url"]
    site = art.get("site") or site_of(seed_url)  # hostname, for display only
    listing = (art.get("explorer_input") or {}).get("listing") or {}
    expected = art.get("total_hint") or listing.get("total_hint") or 0
    saved = {"n": 0}
    prog = {"pages": 0, "rows": 0, "good": 0, "dropped": 0}

    def on_page(batch):
        prog["pages"] += 1
        prog["rows"] += len(batch)
        good, dropped = normalize(batch, seed_url)  # job_ref namespaced on seed_url; drops bad rows
        prog["good"] += len(good)
        prog["dropped"] += dropped
        saved["n"] += store.save_records(good)  # only GOOD records reach Mongo
        pct = f"{prog['good'] / expected * 100:.0f}%" if expected else "?%"
        print(f"  [{site}] batch {prog['pages']} | good {prog['good']}/{expected or '?'} [{pct}] "
              f"dropped={prog['dropped']} saved={saved['n']}")

    res = run_scraper(art["code"], art["allow_hosts"], on_page=on_page,
                      idle_timeout=IDLE_TIMEOUT, hard_cap=HARD_CAP)
    if prog["good"] > 0:
        # We got real records. A CLEAN finish is a normal success; a MID-STREAM crash (res not ok)
        # still saved every batch already yielded, so it is a PARTIAL success — keep the data and
        # leave the scraper active rather than let one bad row/page count toward 'broken'. (A robust
        # scraper shouldn't crash here at all — see the generator's RESILIENCE rules — but production
        # must never retire a scraper that is reliably delivering jobs.) `partial` flags it for review.
        incomplete = (not res["ok"]) or (not res.get("complete", True))
        pct, partial = store.record_success(seed_url, prog["good"], expected, THRESHOLD,
                                            force_partial=incomplete)
        return {"site": site, "ok": True, "pages": res["pages"], "rows": prog["rows"],
                "good": prog["good"], "dropped": prog["dropped"], "saved": saved["n"],
                "expected": expected, "pct": round(pct, 3) if pct is not None else None,
                "killed": res["killed"], "partial": partial,
                "errored_after": res["error"] if not res["ok"] else None}
    # ZERO valid records (errored before any good row, or ran clean but nothing valid) → failure;
    # heals after the threshold.
    broke = store.mark_failure(seed_url)
    reason = res["error"] if not res["ok"] else \
        f"0 valid records ({prog['dropped']} dropped — missing title/description)"
    return {"site": site, "ok": False, "error": reason, "good": prog["good"],
            "dropped": prog["dropped"], "saved": saved["n"], "killed": res["killed"], "broke": broke}


def heal(art):
    from job_scraper.generate.recon import recon
    from job_scraper.generate.generator import generate
    rc = recon(art["seed_url"])
    gen = generate(rc)
    if gen.get("ok") and gen.get("code"):
        ex = (rc or {}).get("usage") or {}
        ge = (gen or {}).get("usage") or {}
        tokens = {"explore": ex, "generate": ge,
                  "total": ex.get("total", 0) + ge.get("total", 0)}
        store.save_artifact(art["seed_url"], gen["code"], gen["allow_hosts"],
                            gen["notes"], explorer_input=rc, tokens=tokens)
        return True
    return False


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


def loop(interval=900, heal_broken=False, workers=None):  # healing uses AI — opt in explicitly
    # Each run_once spawns a Docker container pinned to cpus="2", so concurrency is bounded by
    # `workers` (≈ 2*workers CPU-cores of Docker load) — NOT the artifact count. run_scraper is
    # subprocess/IO-bound (the GIL is released while it waits), so threads give real parallelism.
    workers = workers if workers is not None else int(os.environ.get("EXEC_WORKERS", "5"))
    store._artifacts()  # warm the shared Mongo client + index ONCE, before any thread (no init race)
    print(f"[exec] loop started | interval={interval}s | workers={workers} | "
          f"heal_broken={heal_broken}", flush=True)
    cycle = 0
    while True:
        cycle += 1
        arts = store.active_artifacts()
        n = len(arts)
        print(f"\n[exec] {_ts()} | cycle {cycle} | {n} active artifact(s) | {workers} workers",
              flush=True)
        if not arts:
            print("[exec] no active artifacts — nothing to scrape. Onboard a site "
                  "(`job-scraper onboard <url>`) so it has status='active'.", flush=True)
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
        if heal_broken:
            broken = store.broken_artifacts()
            print(f"[exec] {len(broken)} broken artifact(s) to heal", flush=True)
            for art in broken:  # healing calls the AI generator — keep it serial (heavy, low volume)
                print({"heal": art.get("seed_url"), "ok": heal(art)}, flush=True)
        print(f"[exec] {_ts()} | cycle {cycle} done — sleeping {interval}s until next cycle",
              flush=True)
        time.sleep(interval)
