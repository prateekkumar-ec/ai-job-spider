"""Child process for one eval step. run.py starts it with the eval settings already in the
environment, so job_scraper.config reads them at import. It never imports store or cli, so it
cannot touch Mongo; results go to JSON files only.

    worker.py onboard <case.json> <out_dir>              explore + generate -> onboard.json + code.py
    worker.py scrape  <case.json> <code.py> <out.json>   run code in the sandbox, normalise
    worker.py truth   <case.json> <out.json>             refresh the expected answer from the live site
"""
import sys
import json
import time
import urllib.request
from pathlib import Path

from job_scraper import config
from job_scraper.generate.explorer import explore
from job_scraper.generate.generator import generate
from job_scraper.normalize import normalize
from job_scraper.runner import run_scraper


def _write(path, data):
    Path(path).write_text(json.dumps(data, indent=2, default=str) + "\n")


def _slim(jobs):
    return [{"job_ref": j["job_ref"], "job": {"title": j["job"].get("title"),
             "job_url": j["job"].get("job_url")}} for j in jobs]


def onboard(case_path, out_dir):
    case = json.loads(Path(case_path).read_text())
    seed_url = case["seed_url"]
    out_dir = Path(out_dir)
    res = {"seed_url": seed_url, "model": {"explorer": config.EXPLORER_MODEL,
           "generator": config.GENERATOR_MODEL, "effort": config.REASONING_EFFORT}}
    t0 = time.monotonic()
    try:
        rc = explore(seed_url)
        res["secs_explore"] = round(time.monotonic() - t0, 1)
        res["explore_usage"] = rc.get("usage")
        res["plan"] = rc.get("plan")
        res["blocked"] = rc.get("blocked")
        res["explore_finished"] = "note" not in (rc.get("plan") or {})
        res["no_openings_claimed"] = rc.get("no_openings")
        if not rc.get("blocked"):
            t1 = time.monotonic()
            gen = generate(rc)
            res["secs_generate"] = round(time.monotonic() - t1, 1)
            verify = gen.get("verify") or {}
            verify_jobs, _ = normalize(verify.get("rows") or [], case["cpc_id"], seed_url)
            res["gen"] = {"ok": gen.get("ok"), "notes": gen.get("notes"),
                          "no_openings": gen.get("no_openings"),
                          "allow_hosts": gen.get("allow_hosts"), "usage": gen.get("usage"),
                          "verify_rows": len(verify.get("rows") or []),
                          "verify_jobs": _slim(verify_jobs),
                          "verify_error": verify.get("error"),
                          "verify_logs_tail": (verify.get("logs") or [])[-20:]}
            if gen.get("code"):
                (out_dir / "code.py").write_text(gen["code"])
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"
    res["store_imported"] = "job_scraper.store" in sys.modules
    _write(out_dir / "onboard.json", res)


def _scrape(code, allow_hosts, case):
    r = run_scraper(code, allow_hosts or [])
    jobs, dropped = normalize(r["rows"], case["cpc_id"], case["seed_url"])
    return {"ok": r["ok"], "error": r["error"], "killed": r["killed"], "complete": r["complete"],
            "dropped": dropped, "logs_tail": r["logs"][-20:],
            "jobs": [{k: v for k, v in j.items() if k != "raw"} for j in jobs]}


def scrape(case_path, code_path, out_path):
    case = json.loads(Path(case_path).read_text())
    allow = json.loads(Path(code_path).with_name("onboard.json").read_text())["gen"]["allow_hosts"]
    _write(out_path, _scrape(Path(code_path).read_text(), allow, case))


def truth(case_path, out_path):
    case = json.loads(Path(case_path).read_text())
    expect = case["expect"]
    if expect["kind"] == "no_jobs":
        req = urllib.request.Request(case["seed_url"], headers={"User-Agent": "Mozilla/5.0"})
        html = urllib.request.urlopen(req, timeout=45).read().decode("utf-8", "replace")
        _write(out_path, {"still_empty": expect["empty_marker"] in html})
        return
    ref = _scrape((Path(case_path).parent / "reference.py").read_text(), [], case)
    jobs = list({j["job_ref"]: j for j in ref["jobs"]}.values())  # prod stores one job per job_ref
    _write(out_path, {"titles": [j["job"]["title"] for j in jobs],
                      "reference_ok": ref["ok"] and ref["complete"] and not ref["error"],
                      "reference_error": ref["error"], "reference_killed": ref["killed"]})


if __name__ == "__main__":
    {"onboard": onboard, "scrape": scrape, "truth": truth}[sys.argv[1]](*sys.argv[2:])
