"""Summarise an eval run and compare it with the saved baseline for the same model + effort.

    uv run python evals/report.py evals/runs/<timestamp>
    uv run python evals/report.py evals/runs/<timestamp> --save-baseline

Exit code 1 when any run is a hard fail (fake jobs stored) or the run is INVALID (a case listed
in settings.json has no counted runs: never ran, all skipped or all infra). An invalid run is never
saved as a baseline. Pass-rate drops are flagged for a closer look, not failed: with 3 runs per
site one unlucky run is normal noise.
"""
import sys
import json
import argparse
import statistics
from collections import Counter
from pathlib import Path

EVALS = Path(__file__).resolve().parent
NOT_COUNTED = ("infra", "skipped")


def summarize(lines, expected_cases=()):
    by_case = {name: [] for name in expected_cases}
    for ln in lines:
        by_case.setdefault(ln["case"], []).append(ln)
    cases = {}
    for name, runs in by_case.items():
        valid = [r for r in runs if r["verdict"] not in NOT_COUNTED]
        recalls = [r["recall"] for r in valid if r.get("recall") is not None]
        tokens = [r["tokens_total"] for r in valid if r.get("tokens_total")]
        secs = [(r.get("secs_explore") or 0) + (r.get("secs_generate") or 0) for r in valid]
        cases[name] = {
            "runs": len(valid),
            "passes": sum(r["verdict"] == "pass" for r in valid),
            "verdicts": dict(Counter(r["verdict"] for r in runs)),
            "outcomes": dict(Counter(r["outcome"] for r in valid)),
            "mean_recall": round(statistics.mean(recalls), 2) if recalls else None,
            "median_tokens": int(statistics.median(tokens)) if tokens else None,
            "median_secs": round(statistics.median(secs)) if secs else None,
            "skip_reason": next((r.get("notes") for r in runs if r["verdict"] == "skipped"), None),
            "truth_fetched": next((r["truth_fetched"] for r in runs if r.get("truth_fetched")), None),
        }
    valid_runs = sum(c["runs"] for c in cases.values())
    overall = {
        "pass_rate": round(sum(c["passes"] for c in cases.values()) / valid_runs, 2) if valid_runs else None,
        "sites_all_pass": sum(1 for c in cases.values() if c["runs"] and c["passes"] == c["runs"]),
        "sites": len(cases),
        "hard_fails": sum(c["verdicts"].get("hard_fail", 0) for c in cases.values()),
        "not_counted": sum(sum(c["verdicts"].get(v, 0) for v in NOT_COUNTED) for c in cases.values()),
        "invalid_cases": sorted(n for n, c in cases.items() if c["runs"] == 0) or ([] if cases else ["(no cases)"]),
    }
    return {"cases": cases, "overall": overall}


def _baseline_path(settings):
    s = settings["settings"]
    return EVALS / "baselines" / f"{s['EXPLORER_MODEL']}_{s['REASONING_EFFORT']}.json"


def _fmt(v, suffix=""):
    return "-" if v is None else f"{v}{suffix}"


def print_report(summary, baseline):
    base = (baseline or {}).get("cases", {})
    print(f"\n{'case':<16}{'pass':>7}{'baseline':>10}{'recall':>8}{'tokens':>9}{'secs':>6}  outcomes")
    flags = []
    for name, c in sorted(summary["cases"].items()):
        b = base.get(name)
        bpass = f"{b['passes']}/{b['runs']}" if b else "-"
        tok = f"{c['median_tokens'] // 1000}K" if c["median_tokens"] else "-"
        outs = ", ".join(f"{k}×{v}" for k, v in sorted(c["outcomes"].items()))
        print(f"{name:<16}{c['passes']:>3}/{c['runs']:<3}{bpass:>10}{_fmt(c['mean_recall']):>8}{tok:>9}"
              f"{_fmt(c['median_secs']):>6}  {outs}")
        if b and b.get("truth_fetched") and c["truth_fetched"] and b["truth_fetched"] != c["truth_fetched"]:
            flags.append(f"TRUTH      {name}: baseline scored against truth from {b['truth_fetched']}, "
                         f"this run against {c['truth_fetched']}; the pass counts are not like for like")
        if c["verdicts"].get("hard_fail"):
            flags.append(f"HARD FAIL  {name}: stored fake jobs in {c['verdicts']['hard_fail']} run(s)")
        if b and b["runs"] and b["passes"] == b["runs"] and c["runs"] and c["passes"] <= c["runs"] // 3:
            flags.append(f"CHECK      {name}: {b['passes']}/{b['runs']} in baseline, now {c['passes']}/{c['runs']}")
        if not c["verdicts"]:
            flags.append(f"NOT RUN    {name}: no results (was the run interrupted?)")
        elif c["verdicts"].get("skipped"):
            flags.append(f"SKIPPED    {name}: {c['skip_reason']}")
        elif c["runs"] == 0:
            flags.append(f"ALL INFRA  {name}: no run could be scored (rate limit, network or Docker)")
    o = summary["overall"]
    bo = (baseline or {}).get("overall", {})
    print(f"\npass rate {_fmt(o['pass_rate'])} (baseline {_fmt(bo.get('pass_rate'))}) | "
          f"sites passing every run {o['sites_all_pass']}/{o['sites']} | hard fails {o['hard_fails']} | "
          f"runs not counted (infra/skipped) {o['not_counted']}")
    if o["invalid_cases"]:
        flags.append(f"INVALID    no counted runs for: {', '.join(o['invalid_cases'])} — "
                     "fix the cause and re-run; this run cannot be a baseline")
    for f in flags:
        print(f)
    return 1 if o["hard_fails"] or o["invalid_cases"] else 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--save-baseline", action="store_true")
    args = ap.parse_args(argv)
    run_dir = Path(args.run_dir)
    lines = [json.loads(ln) for ln in (run_dir / "results.jsonl").read_text().splitlines() if ln.strip()]
    settings = json.loads((run_dir / "settings.json").read_text())
    summary = summarize(lines, settings.get("cases", ()))

    bpath = _baseline_path(settings)
    baseline = json.loads(bpath.read_text()) if bpath.exists() else None
    code = print_report(summary, baseline)
    if args.save_baseline and summary["overall"]["invalid_cases"]:
        print("baseline NOT saved: the run is invalid")
    elif args.save_baseline:
        bpath.parent.mkdir(exist_ok=True)
        bpath.write_text(json.dumps({**summary, "from_run": run_dir.name,
                                     "settings": settings["settings"]}, indent=2) + "\n")
        print(f"baseline saved -> {bpath.relative_to(EVALS.parent)}")
    return code


if __name__ == "__main__":
    sys.exit(main())
