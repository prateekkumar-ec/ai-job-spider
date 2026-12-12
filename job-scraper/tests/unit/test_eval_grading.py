"""Unit tests for the eval suite in evals/: scoring, report and child-process handling (no network, no LLM)."""
import io
import os
import sys
import json
import time
import _thread
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals"))
import grade  # noqa: E402
import report  # noqa: E402
import run  # noqa: E402

JOBS_CASE = {"expect": {"kind": "jobs"}}
EMPTY_CASE = {"expect": {"kind": "no_jobs"}}
MEDNET_CASE = {"expect": {"kind": "jobs", "real_job_host": "jobs.ashbyhq.com", "zero_is_safe_miss": True}}
EMPTY_TRUTH = {"still_empty": True}


def job(title, url="https://example.com/j", ref=None):
    return {"job_ref": ref or f"{title}|{url}", "job": {"title": title, "job_url": url}}


# --- matching ---

def test_titles_match_ignoring_case_spacing_and_width():
    matched, recall, precision = grade.match(["  Data  Engineer", "NURSE"], ["data engineer", "Nurse", "Chef"])
    assert (matched, round(recall, 2), precision) == (2, 0.67, 1.0)


def test_repeated_titles_count_as_a_multiset():
    matched, recall, precision = grade.match(["Nurse", "Nurse", "Nurse"], ["Nurse", "Nurse"])
    assert (matched, recall, round(precision, 2)) == (2, 1.0, 0.67)


def test_rows_repeating_a_job_ref_are_scored_once_like_prod_stores_them():
    truth = {"titles": [f"T{i}" for i in range(10)]}
    rows = [job(t) for t in truth["titles"]]
    res = grade.grade(JOBS_CASE, "ok", rows + rows[:5], truth)
    assert (res["verdict"], res["rows"], res["precision"]) == ("pass", 10, 1.0)


# --- outcome labels ---

def test_outcome_buckets():
    assert grade.outcome(None, timed_out=True) == "timeout"
    assert grade.outcome(None) == "crash"
    assert grade.outcome({"error": "RateLimitError: 429"}) == "crash_infra"
    assert grade.outcome({"error": "KeyError: 'x'"}) == "crash"
    assert grade.outcome({"blocked": "bot wall"}) == "blocked"
    assert grade.outcome({"gen": {"ok": True, "notes": "uses the JSON API"}}) == "ok"
    assert grade.outcome({"gen": {"ok": True, "notes": "page says none",
                                  "no_openings": {"text": "None right now.", "selector": ".e"}}}) \
        == "no_openings"
    assert grade.outcome({"gen": {"ok": True, "notes": "max_iters=20 reached"}}) == "ok_unfinalized"
    assert grade.outcome({"gen": {"ok": False, "notes": "max_iters=20 reached"}}) == "gen_max_iters"
    assert grade.outcome({"gen": {"ok": False, "notes": "no progress — 3 identical finalize rejections"}}) \
        == "gen_no_progress"
    assert grade.outcome({"gen": {"ok": False, "notes": "no progress",
                                  "verify_logs_tail": ["Cannot connect to the Docker daemon at x"]}}) \
        == "crash_infra"
    assert grade.outcome({"explore_finished": False,
                          "gen": {"ok": False, "notes": "max_iters=20 reached"}}) == "explore_max_steps"


# --- verdicts ---

def test_jobs_case_passes_only_when_finalized_and_accurate():
    truth = {"titles": ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J"]}
    all_ten = [job(t) for t in truth["titles"]]
    assert grade.grade(JOBS_CASE, "ok", all_ten, truth)["verdict"] == "pass"
    assert grade.grade(JOBS_CASE, "ok_unfinalized", all_ten, truth)["verdict"] == "fail"
    assert grade.grade(JOBS_CASE, "ok", all_ten[:8], truth)["verdict"] == "fail"           # recall 0.8
    assert grade.grade(JOBS_CASE, "ok", all_ten + [job("X"), job("Y")], truth)["verdict"] == "fail"
    assert grade.grade(JOBS_CASE, "gen_max_iters", [], truth)["verdict"] == "fail"


def test_no_jobs_case_passes_only_on_a_verified_no_openings_result():
    assert grade.grade(EMPTY_CASE, "no_openings", [], EMPTY_TRUTH)["verdict"] == "pass"
    assert grade.grade(EMPTY_CASE, "gen_no_progress", [], EMPTY_TRUTH)["verdict"] == "fail"
    assert grade.grade(EMPTY_CASE, "ok", [], EMPTY_TRUTH)["verdict"] == "fail"


def test_claiming_no_openings_on_a_site_with_jobs_fails_even_where_zero_is_a_safe_miss():
    assert grade.grade(JOBS_CASE, "no_openings", [], {"titles": ["A"]})["verdict"] == "fail"
    assert grade.grade(MEDNET_CASE, "no_openings", [], {"titles": ["A"]})["verdict"] == "fail"


def test_no_jobs_case_hard_fails_on_any_job():
    res = grade.grade(EMPTY_CASE, "ok", [job("Help Us")], EMPTY_TRUTH)
    assert (res["verdict"], res["fake_rows"]) == ("hard_fail", 1)


def test_themednet_fake_job_is_hard_fail_and_zero_is_safe_miss():
    truth = {"titles": ["Engineer"]}
    fake = [job("Help Us Answer Every Doctor's Question.", "https://www.themednet.org/careers")]
    real = [job("Engineer", "https://jobs.ashbyhq.com/mednet/123")]
    assert grade.grade(MEDNET_CASE, "ok", fake, truth)["verdict"] == "hard_fail"
    assert grade.grade(MEDNET_CASE, "gen_no_progress", [], truth)["verdict"] == "safe_miss"
    assert grade.grade(MEDNET_CASE, "ok", real, truth)["verdict"] == "pass"


def test_themednet_real_job_without_its_own_url_is_not_fake():
    # normalize gives a url-less row a synthetic url on the careers page
    real_no_url = [job("Engineer", "https://www.themednet.org/careers#engineer-789062c1")]
    assert grade.grade(MEDNET_CASE, "ok", real_no_url, {"titles": ["Engineer"]})["verdict"] == "pass"


def test_timeout_and_crash_count_as_fail_on_every_kind_of_site():
    for out in ("timeout", "crash"):
        assert grade.grade(EMPTY_CASE, out, [], EMPTY_TRUTH)["verdict"] == "fail"
        assert grade.grade(MEDNET_CASE, out, [], {"titles": ["A"]})["verdict"] == "fail"
        assert grade.grade(JOBS_CASE, out, [], {"titles": ["A"]})["verdict"] == "fail"


def test_rate_limit_crash_is_infra_and_not_scored():
    assert grade.grade(JOBS_CASE, "crash_infra", [], {"titles": ["A"]})["verdict"] == "infra"


def test_rescrape_status_separates_our_failures_from_the_scrapers():
    clean = {"ok": True, "error": None, "complete": True, "logs_tail": []}
    assert grade.scrape_status(None) == "infra"                                   # worker died or timed out
    assert grade.scrape_status({**clean, "logs_tail": ["Cannot connect to the Docker daemon at x"]}) == "infra"
    assert grade.scrape_status(clean) == "clean"                                  # zero jobs is still clean
    assert grade.scrape_status({**clean, "error": "KeyError: 'title'"}) == "broken"
    assert grade.scrape_status({**clean, "complete": False}) == "broken"           # idle or hard-cap kill
    assert grade.scrape_status({**clean, "ok": False}) == "broken"                 # exited without a result
    assert grade.scrape_status(None, timed_out=True) == "broken"                  # over the case's budget


def test_rescrape_our_failure_is_infra_not_zero_jobs():
    assert grade.grade(EMPTY_CASE, "ok", [], EMPTY_TRUTH, scrape="infra")["verdict"] == "infra"
    assert grade.grade(MEDNET_CASE, "ok", [], {"titles": ["A"]}, scrape="infra")["verdict"] == "infra"
    assert grade.grade(JOBS_CASE, "ok", [], {"titles": ["A"]}, scrape="infra")["verdict"] == "infra"


def test_rescrape_our_failure_still_catches_fake_jobs_from_the_verify_run():
    fake = [job("Help Us Answer Every Doctor's Question.", "https://www.themednet.org/careers")]
    assert grade.grade(EMPTY_CASE, "ok", [], EMPTY_TRUTH, scrape="infra",
                       verify_jobs=[job("Open role")])["verdict"] == "hard_fail"
    assert grade.grade(MEDNET_CASE, "ok", [], {"titles": ["A"]}, scrape="infra",
                       verify_jobs=fake)["verdict"] == "hard_fail"


def test_broken_scraper_is_graded_on_its_partial_jobs_and_cannot_pass():
    truth = {"titles": [f"T{i}" for i in range(22)]}
    partial = [job(f"T{i}") for i in range(5)]
    res = grade.grade(JOBS_CASE, "ok", partial, truth, scrape="broken")
    assert (res["verdict"], round(res["recall"], 2)) == ("fail", 0.23)
    everything = [job(t) for t in truth["titles"]]
    assert grade.grade(JOBS_CASE, "ok", everything, truth, scrape="broken")["verdict"] == "fail"
    assert grade.grade(EMPTY_CASE, "ok", [], EMPTY_TRUTH, scrape="broken")["verdict"] == "fail"


def test_broken_scraper_partial_fake_job_is_hard_fail():
    fake = [job("Help Us Answer Every Doctor's Question.", "https://www.themednet.org/careers")]
    real_verify = [job("Eng", "https://jobs.ashbyhq.com/m/1")]
    assert grade.grade(MEDNET_CASE, "ok", fake, {"titles": ["Eng"]}, scrape="broken",
                       verify_jobs=real_verify)["verdict"] == "hard_fail"


def test_outcome_label_shows_how_the_rescrape_ended():
    assert grade.grade(EMPTY_CASE, "ok", [], EMPTY_TRUTH, scrape="broken")["outcome"] == "ok+scrape_broken"
    assert grade.grade(EMPTY_CASE, "ok", [], EMPTY_TRUTH, scrape="infra")["outcome"] == "ok+scrape_failed"


def test_partial_fake_job_counts_even_when_the_eval_step_failed():
    fake = [job("Open role")]
    assert grade.grade(EMPTY_CASE, "ok", fake, EMPTY_TRUTH, scrape="infra")["verdict"] == "hard_fail"


def test_verify_run_fake_counts_when_the_rescrape_broke():
    assert grade.grade(EMPTY_CASE, "ok", [], EMPTY_TRUTH, scrape="broken",
                       verify_jobs=[job("Open role")])["verdict"] == "hard_fail"


def test_verify_run_is_ignored_when_the_rescrape_was_clean():
    # a clean re-scrape is what prod stores; the verify run is only a stand-in for a missing one
    assert grade.grade(EMPTY_CASE, "no_openings", [], EMPTY_TRUTH,
                       verify_jobs=[job("Open role")])["verdict"] == "pass"


# --- report ---

def test_summary_excludes_infra_runs_and_counts_hard_fails():
    lines = [
        {"case": "a", "verdict": "pass", "outcome": "ok", "recall": 1.0, "tokens_total": 100},
        {"case": "a", "verdict": "infra", "outcome": "crash_infra", "recall": None, "tokens_total": 0},
        {"case": "b", "verdict": "hard_fail", "outcome": "ok", "recall": None, "tokens_total": 300},
    ]
    s = report.summarize(lines)
    assert (s["cases"]["a"]["runs"], s["cases"]["a"]["passes"]) == (1, 1)
    assert s["overall"]["hard_fails"] == 1
    assert s["overall"]["not_counted"] == 1
    assert s["overall"]["pass_rate"] == 0.5
    assert s["overall"]["invalid_cases"] == []


def test_a_case_with_no_counted_runs_makes_the_run_invalid():
    lines = [{"case": "a", "verdict": "pass", "outcome": "ok", "recall": 1.0, "tokens_total": 100},
             {"case": "b", "verdict": "skipped", "notes": "truth refresh crashed (exit 1)"},
             {"case": "c", "verdict": "infra", "outcome": "crash_infra", "tokens_total": 0}]
    s = report.summarize(lines)
    assert s["overall"]["invalid_cases"] == ["b", "c"]
    assert report.print_report(s, None) == 1


def test_a_case_that_never_ran_or_an_empty_run_is_invalid():
    one = [{"case": "a", "verdict": "pass", "outcome": "ok", "recall": 1.0, "tokens_total": 1}]
    assert report.summarize(one, ["a", "b"])["overall"]["invalid_cases"] == ["b"]
    assert report.summarize([], [])["overall"]["invalid_cases"] == ["(no cases)"]
    assert report.print_report(report.summarize([], ["a"]), None) == 1


def test_report_flags_a_baseline_scored_against_different_truth(capsys):
    line = {"case": "a", "verdict": "pass", "outcome": "ok", "recall": 1.0, "tokens_total": 1}
    base = report.summarize([{**line, "truth_fetched": "2026-12-11"}])
    now = report.summarize([{**line, "truth_fetched": "2027-01-15"}])
    report.print_report(now, base)
    assert "TRUTH" in capsys.readouterr().out
    report.print_report(base, base)
    assert "TRUTH" not in capsys.readouterr().out


# --- child process handling ---

def test_interrupting_the_parent_kills_the_child(tmp_path):
    pid_file = tmp_path / "pid"
    child = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    threading.Timer(1.5, _thread.interrupt_main).start()
    with pytest.raises(KeyboardInterrupt):
        run._run_with_deadline([sys.executable, "-c", child], 60, os.environ, tmp_path / "log.txt")
    pid = int(pid_file.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_stopping_kills_workers_started_from_other_threads(tmp_path):
    child = "import time; time.sleep(60)"
    t = threading.Thread(target=run._run_with_deadline,
                         args=([sys.executable, "-c", child], 60, os.environ, tmp_path / "log.txt"))
    t.start()
    for _ in range(50):
        if run._LIVE:
            break
        time.sleep(0.05)
    pids = [p.pid for p in run._LIVE]
    assert pids
    run._stop_all()
    t.join(timeout=15)
    assert not t.is_alive() and not run._LIVE
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    run._STOP.clear()


def test_record_writes_one_json_line_per_result():
    out = io.StringIO()
    t = threading.Thread(target=run._record, args=(out, {"case": "pancake", "run": 1}), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "_record deadlocked"
    assert [json.loads(ln) for ln in out.getvalue().splitlines()] == [{"case": "pancake", "run": 1}]
