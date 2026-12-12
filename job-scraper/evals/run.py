"""Run the LLM eval suite: real onboarding (explore + generate) on the golden cases, N times each,
against the live web. Results go to evals/runs/<timestamp>/, never to Mongo.

    uv run python evals/run.py                                  # every case, 3 runs each
    uv run python evals/run.py --cases pancake,bebercamp --runs 1
    uv run python evals/run.py --effort low --tag low-effort    # try a settings change
    uv run python evals/run.py --refresh-truth                  # re-fetch the expected answers first
    uv run python evals/run.py --truth-only                     # only re-fetch them (no LLM)
    uv run python evals/run.py --parallel 2                     # two sites at a time

--parallel N works on N different sites at once; one site's runs always go one after another, so
a careers site never sees more than one eval browser at a time.

Each case is a folder evals/cases/<name>/ with case.json, reference.py (sites with jobs) and
truth.json. The expected answer is fetched once into truth.json and reused by every later run, so
runs on different days compare against the same truth. Re-fetch it with --refresh-truth when the
live site has clearly moved on.
"""
import os
import sys
import json
import signal
import argparse
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import grade
import report

EVALS = Path(__file__).resolve().parent
ROOT = EVALS.parent
WORKER = EVALS / "worker.py"

# the onboarding settings prod runs with; --model / --effort override them for an experiment
PROD = {"OPENAI_MODEL": "gpt-6-luna", "EXPLORER_MODEL": "gpt-6-luna", "GENERATOR_MODEL": "gpt-6-luna",
        "REASONING_EFFORT": "medium", "HEADLESS": "0", "SLOWMO": "300", "USE_PROXIES": "0"}
QUIET = {"DUMP": "0", "LOG_NET": "0", "SHOW_LLM_REASONING": "0"}
NO_MONGO = {"MONGO_URI": "mongodb://127.0.0.1:1/", "MONGO_DB": "job_scraper_eval"}

ONBOARD_TIMEOUT = 1800   # prod's onboarding limit; a case's max_secs replaces it
STEP_TIMEOUT = 2100      # truth refresh and final scrape: run_scraper's 1800 s hard cap plus teardown


_LIVE = set()                    # worker processes still running, so an abort can stop all of them
_LIVE_LOCK = threading.Lock()
_STOP = threading.Event()        # set on abort: no new runs start
_OUT_LOCK = threading.Lock()     # one results.jsonl line / console line at a time


def _say(text):
    with _OUT_LOCK:
        print(text, flush=True)


def _record(results, line):
    with _OUT_LOCK:
        results.write(json.dumps(line, default=str) + "\n")
        results.flush()


def _kill_group(proc, grace):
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


def _run_with_deadline(argv, timeout, env, log_path, grace=60):
    # Returns the exit code, or None if the process group had to be killed for overrunning `timeout`.
    with open(log_path, "a") as log:
        proc = subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True, cwd=ROOT)
        with _LIVE_LOCK:
            _LIVE.add(proc)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc, grace)
            return None
        except BaseException:
            # the child runs in its own session, so Ctrl-C never reaches it: stop it before leaving
            _kill_group(proc, 10)
            raise
        finally:
            with _LIVE_LOCK:
                _LIVE.discard(proc)


def _stop_all():
    _STOP.set()
    with _LIVE_LOCK:
        procs = list(_LIVE)
    for proc in procs:
        _kill_group(proc, 10)


def _read(path):
    return json.loads(path.read_text()) if path.exists() else None


def _tokens(usage):
    return (usage or {}).get("input", 0) + (usage or {}).get("output", 0)


def _settings(args):
    s = dict(PROD)
    if args.model:
        s.update(OPENAI_MODEL=args.model, EXPLORER_MODEL=args.model, GENERATOR_MODEL=args.model)
    if args.effort:
        s["REASONING_EFFORT"] = args.effort
    return s


def _git_commit():
    r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, cwd=ROOT)
    return r.stdout.strip() or None


def _stale_reason(case, exit_code, truth):
    if exit_code is None:
        return "truth refresh timed out"
    if exit_code != 0 or truth is None:
        return f"truth refresh crashed (exit {exit_code})"
    if case["expect"]["kind"] == "no_jobs":
        return None if truth["still_empty"] else "empty-state text is gone (the site may be hiring now)"
    if not truth["reference_ok"]:
        return "reference scraper did not finish cleanly"
    return None if truth["titles"] else "reference scraper found no jobs"


def _fetch_truth(case_path, case, env, case_dir):
    """Fetch the expected answer live. Returns (truth, None), or (None, reason) when it can't be trusted."""
    fresh = case_dir / "truth.fetched.json"
    code = _run_with_deadline([sys.executable, str(WORKER), "truth", str(case_path), str(fresh)],
                              STEP_TIMEOUT, env, case_dir / "truth.log")
    truth = _read(fresh) if code == 0 else None
    reason = _stale_reason(case, code, truth)
    if reason:
        return None, reason
    truth["fetched"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    (case_path.parent / "truth.json").write_text(json.dumps(truth, indent=2) + "\n")
    return truth, None


def _load_case(case_path):
    return {**json.loads(case_path.read_text()), "name": case_path.parent.name}


def run_case(case_path, runs, env, run_dir, results, refresh_truth):
    case = _load_case(case_path)
    name = case["name"]
    case_dir = run_dir / name
    case_dir.mkdir(parents=True, exist_ok=True)

    saved = case_path.parent / "truth.json"
    if refresh_truth or not saved.exists():
        truth, reason = _fetch_truth(case_path, case, env, case_dir)
        if reason:
            _say(f"  {name}: SKIPPED — {reason} (see {name}/truth.log)")
            _record(results, {"case": name, "verdict": "skipped", "notes": reason})
            return
    else:
        truth = json.loads(saved.read_text())
    (case_dir / "truth.json").write_text(json.dumps(truth, indent=2) + "\n")
    budget = case.get("max_secs", ONBOARD_TIMEOUT)
    _say(f"  {name}: expected answer from {truth['fetched']}, time budget {budget} s per step")

    for i in range(1, runs + 1):
        if _STOP.is_set():
            return
        rdir = case_dir / str(i)
        rdir.mkdir(exist_ok=True)
        exit_code = _run_with_deadline([sys.executable, str(WORKER), "onboard", str(case_path), str(rdir)],
                                       budget, env, rdir / "log.txt")
        if _STOP.is_set():
            return
        onboard = _read(rdir / "onboard.json") if exit_code is not None else None
        if onboard and onboard.get("store_imported"):
            raise SystemExit("ABORT: the onboarding child imported job_scraper.store — evals must never touch Mongo")
        out = grade.outcome(onboard, timed_out=exit_code is None)
        gen = (onboard or {}).get("gen") or {}

        jobs, scrape = [], "clean"
        if out in ("ok", "ok_unfinalized", "no_openings") and (rdir / "code.py").exists():
            scode = _run_with_deadline([sys.executable, str(WORKER), "scrape", str(case_path),
                                        str(rdir / "code.py"), str(rdir / "scrape.json")],
                                       budget, env, rdir / "log.txt")
            if _STOP.is_set():
                return
            scraped = _read(rdir / "scrape.json") if scode == 0 else None
            scrape = grade.scrape_status(scraped, timed_out=scode is None)
            # prod keeps every batch streamed before an error, so partial jobs are graded too
            jobs = scraped["jobs"] if scraped else []

        g = grade.grade(case, out, jobs, truth, scrape=scrape, verify_jobs=gen.get("verify_jobs", []))
        ob = onboard or {}
        line = {"case": name, "run": i, **g, "truth_fetched": truth["fetched"],
                "tokens_explore": _tokens(ob.get("explore_usage")),
                "tokens_generate": _tokens((ob.get("gen") or {}).get("usage")),
                "steps_explore": (ob.get("explore_usage") or {}).get("calls"),
                "iters_generate": ((ob.get("gen") or {}).get("usage") or {}).get("calls"),
                "secs_explore": ob.get("secs_explore"), "secs_generate": ob.get("secs_generate"),
                "notes": (ob.get("gen") or {}).get("notes") or ob.get("blocked") or ob.get("error")}
        line["tokens_total"] = line["tokens_explore"] + line["tokens_generate"]
        _record(results, line)
        rec = "" if g["recall"] is None else f" recall={g['recall']:.2f}"
        _say(f"  {name} run {i}/{runs}: {g['verdict'].upper()} ({out}, {g['rows']} jobs{rec}, "
             f"{line['tokens_total'] // 1000}K tokens)")


def _truth_only(case_paths, env, run_dir):
    failed = 0
    for p in case_paths:
        case = _load_case(p)
        case_dir = run_dir / case["name"]
        case_dir.mkdir()
        truth, reason = _fetch_truth(p, case, env, case_dir)
        if reason:
            failed += 1
            print(f"  {case['name']}: NOT saved — {reason} (see {run_dir.name}/{case['name']}/truth.log)")
        elif case["expect"]["kind"] == "no_jobs":
            print(f"  {case['name']}: saved (still shows its empty-state text)")
        else:
            print(f"  {case['name']}: saved ({len(truth['titles'])} jobs)")
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", help="comma-separated case names (default: all in evals/cases)")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--model", help="override the model for both stages")
    ap.add_argument("--effort", help="override REASONING_EFFORT")
    ap.add_argument("--tag", default="", help="label added to the run folder name")
    ap.add_argument("--refresh-truth", action="store_true",
                    help="re-fetch the expected answers from the live sites before the runs")
    ap.add_argument("--parallel", type=int, default=1, help="how many different sites to work on at once")
    ap.add_argument("--truth-only", action="store_true",
                    help="only re-fetch the expected answers into each case's truth.json; no onboarding, no LLM")
    args = ap.parse_args()

    case_paths = sorted((EVALS / "cases").glob("*/case.json"))
    if args.cases:
        wanted = set(args.cases.split(","))
        case_paths = [p for p in case_paths if p.parent.name in wanted]
        missing = wanted - {p.parent.name for p in case_paths}
        if missing:
            sys.exit(f"unknown case(s): {', '.join(sorted(missing))}")

    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        sys.exit("Docker is not running: start Docker Desktop first (the sandbox needs it)")
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))
    settings = _settings(args)
    env = {**os.environ, **settings, **QUIET, **NO_MONGO}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_dir = EVALS / "runs" / (stamp + (f"-{args.tag}" if args.tag else "") + ("-truth" if args.truth_only else ""))
    run_dir.mkdir(parents=True)
    if args.truth_only:
        sys.exit(_truth_only(case_paths, env, run_dir))
    (run_dir / "settings.json").write_text(json.dumps(
        {"settings": settings, "runs": args.runs, "parallel": args.parallel,
         "cases": [p.parent.name for p in case_paths],
         "commit": _git_commit(), "started": stamp}, indent=2) + "\n")

    print(f"eval run -> {run_dir.relative_to(ROOT)}  ({len(case_paths)} cases x {args.runs} runs, "
          f"{settings['EXPLORER_MODEL']} / effort {settings['REASONING_EFFORT']}, "
          f"{args.parallel} site(s) at a time)", flush=True)
    with open(run_dir / "results.jsonl", "w") as results, \
            ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        futures = [pool.submit(run_case, p, args.runs, env, run_dir, results, args.refresh_truth)
                   for p in case_paths]
        try:
            for f in futures:
                f.result()
        except BaseException:
            # Ctrl-C, SIGTERM or an abort in one site: stop every worker, start nothing new
            _stop_all()
            pool.shutdown(wait=True, cancel_futures=True)
            raise

    sys.exit(report.main([str(run_dir)]))


if __name__ == "__main__":
    main()
