import os
import time
from urllib.parse import urlparse
from job_scraper.runner import run_scraper
from job_scraper.normalize import normalize
from job_scraper import store

THRESHOLD = float(os.environ.get("OK_SUCCESS_THRESHOLD", "0.8"))
IDLE_TIMEOUT = int(os.environ.get("OK_IDLE_TIMEOUT", "300"))
HARD_CAP = int(os.environ.get("OK_HARD_CAP", "1800"))


def site_of(url):
    return urlparse(url).hostname


def run_once(art):
    site = art["_id"]
    listing = (art.get("explorer_input") or {}).get("listing") or {}
    expected = art.get("total_hint") or listing.get("total_hint") or 0
    saved = {"n": 0}
    prog = {"pages": 0, "rows": 0}

    def on_page(batch):
        prog["pages"] += 1
        prog["rows"] += len(batch)
        saved["n"] += store.save_records(normalize(batch, site))
        pct = f"{prog['rows'] / expected * 100:.0f}%" if expected else "?%"
        print(f"  [{site}] batch {prog['pages']} | "
              f"{prog['rows']}/{expected or '?'} [{pct}] saved={saved['n']}")

    res = run_scraper(art["code"], art["allow_hosts"], on_page=on_page,
                      idle_timeout=IDLE_TIMEOUT, hard_cap=HARD_CAP)
    if res["ok"]:
        got = len(res["rows"]) if res["rows"] else 0
        incomplete = not res.get("complete", True)
        pct, partial = store.record_success(site, got, expected, THRESHOLD,
                                            force_partial=incomplete)
        return {"site": site, "ok": True, "pages": res["pages"], "rows": got,
                "saved": saved["n"], "expected": expected,
                "pct": round(pct, 3) if pct is not None else None,
                "killed": res["killed"], "partial": partial}
    broke = store.mark_failure(site)
    return {"site": site, "ok": False, "error": res["error"],
            "killed": res["killed"], "saved": saved["n"], "broke": broke}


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
        store.save_artifact(art["_id"], gen["code"], gen["allow_hosts"],
                            art["seed_url"], gen["notes"], explorer_input=rc, tokens=tokens)
        return True
    return False


def loop(interval=900, heal_broken=True):
    while True:
        for art in store.active_artifacts():
            print(run_once(art))
        if heal_broken:
            for art in store.broken_artifacts():
                print({"heal": art["_id"], "ok": heal(art)})
        time.sleep(interval)
