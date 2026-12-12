"""Scoring for one eval run. Pure functions: no network, no LLM, no Docker."""
import re
import unicodedata
from collections import Counter
from urllib.parse import urlparse

RECALL_MIN = 0.9
PRECISION_MIN = 0.9

GEN_EXIT_NOTES = ("max_iters=", "no progress")
DOCKER_DOWN = "Cannot connect to the Docker daemon"
INFRA_MARKERS = ("RateLimit", "429", "APIConnection", "APITimeout", "InternalServerError",
                 "ERR_NETWORK", "ERR_INTERNET_DISCONNECTED", DOCKER_DOWN)


def norm_title(title):
    t = unicodedata.normalize("NFKC", title or "").casefold()
    return re.sub(r"\s+", " ", t).strip()


def outcome(onboard, timed_out=False):
    """Bucket one onboarding attempt. onboard is the child's onboard.json (None if it never wrote one)."""
    if timed_out:
        return "timeout"
    if onboard is None:
        return "crash"
    if onboard.get("error"):
        return "crash_infra" if any(m in onboard["error"] for m in INFRA_MARKERS) else "crash"
    if onboard.get("blocked"):
        return "blocked"
    gen = onboard.get("gen")
    if gen is None:
        return "crash"
    if DOCKER_DOWN in "\n".join(gen.get("verify_logs_tail") or []):
        return "crash_infra"
    notes = gen.get("notes") or ""
    if gen.get("ok"):
        if notes.startswith(GEN_EXIT_NOTES):
            return "ok_unfinalized"
        return "no_openings" if gen.get("no_openings") else "ok"
    if onboard.get("explore_finished") is False:
        return "explore_max_steps"
    if notes.startswith("max_iters="):
        return "gen_max_iters"
    if notes.startswith("no progress"):
        return "gen_no_progress"
    return "gen_failed"


def scrape_status(scraped, timed_out=False):
    """clean: the generated scraper ran to the end (zero jobs included); broken: it raised, hung, hit
    the hard cap, exited without a result or went over the case's time budget; infra: the eval step
    itself failed (worker crash, Docker down)."""
    if timed_out:
        return "broken"
    if scraped is None or DOCKER_DOWN in "\n".join(scraped.get("logs_tail") or []):
        return "infra"
    if scraped["ok"] and scraped["error"] is None and scraped["complete"]:
        return "clean"
    return "broken"


def dedupe(jobs):
    # prod upserts jobs on job_ref, so a repeated row is stored once
    seen, out = set(), []
    for j in jobs:
        ref = j.get("job_ref")
        if ref is None or ref not in seen:
            seen.add(ref)
            out.append(j)
    return out


def match(emitted_titles, truth_titles):
    """Multiset match on normalised titles. Returns (matched, recall, precision)."""
    got, want = Counter(map(norm_title, emitted_titles)), Counter(map(norm_title, truth_titles))
    matched = sum((got & want).values())
    recall = matched / sum(want.values()) if want else None
    precision = matched / sum(got.values()) if got else None
    return matched, recall, precision


def fake_jobs(case, jobs, truth):
    """Jobs that cannot be a real posting: any job on a no-openings site; on a site with a known
    real job host, a job that is neither on that host nor titled like a real posting."""
    expect = case["expect"]
    if expect["kind"] == "no_jobs":
        return list(jobs)
    real_host = expect.get("real_job_host")
    if not real_host:
        return []
    real_titles = {norm_title(t) for t in truth.get("titles", [])}
    return [j for j in jobs
            if urlparse(j["job"].get("job_url") or "").hostname != real_host
            and norm_title(j["job"].get("title")) not in real_titles]


def grade(case, out, jobs, truth, scrape="clean", verify_jobs=()):
    """Verdict for one run.

    case:        the case file dict (expect.kind is "jobs" or "no_jobs")
    out:         the outcome label from outcome()
    jobs:        normalised jobs from re-running the generated scraper, only when prod would store
                 it (else []); partial when that re-run did not finish
    truth:       {"titles": [...]} for kind=jobs, {"still_empty": bool} for kind=no_jobs
    scrape:      scrape_status() of that re-run
    verify_jobs: normalised jobs from generate()'s own verify run, used to catch fake jobs when the
                 re-run could not happen
    """
    label = {"clean": out, "broken": out + "+scrape_broken", "infra": out + "+scrape_failed"}[scrape]
    jobs = dedupe(jobs)
    res = {"outcome": label, "rows": len(jobs), "matched": None, "recall": None,
           "precision": None, "fake_rows": 0}

    if out == "crash_infra":
        return {**res, "outcome": out, "verdict": "infra"}
    if out in ("timeout", "crash"):
        return {**res, "outcome": out, "verdict": "fail"}

    # when the re-scrape did not finish, generate's verify run stands in for the rows it never reached
    checked = jobs if scrape == "clean" else dedupe(list(jobs) + list(verify_jobs))
    res["fake_rows"] = len(fake_jobs(case, checked, truth))
    if res["fake_rows"]:
        return {**res, "verdict": "hard_fail"}
    if scrape == "infra":
        return {**res, "verdict": "infra"}
    if case["expect"]["kind"] == "no_jobs":
        # the right answer is a stored scraper that found the page's no-openings statement
        return {**res, "verdict": "pass" if out == "no_openings" and scrape == "clean" else "fail"}
    if out == "no_openings":
        # the site has jobs, so claiming it has none would hide them
        return {**res, "verdict": "fail"}

    matched, recall, precision = match([j["job"].get("title") for j in jobs], truth["titles"])
    res.update(matched=matched, recall=recall, precision=precision)
    if scrape == "broken":
        return {**res, "verdict": "fail"}
    if not jobs:
        return {**res, "verdict": "safe_miss" if case["expect"].get("zero_is_safe_miss") else "fail"}
    ok = out == "ok" and recall >= RECALL_MIN and precision >= PRECISION_MIN
    return {**res, "verdict": "pass" if ok else "fail"}
