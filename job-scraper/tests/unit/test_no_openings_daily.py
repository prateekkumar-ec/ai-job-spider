"""The daily run of a page that states it has no openings (executor.run_once with the sandbox and the
database faked)."""
import pytest

from job_scraper.execute import executor
from job_scraper.no_openings import CHANGED_MESSAGE, CHANGED_REASON

EVIDENCE = {"text": "None right now.", "selector": ".lp-crs-empty", "url": "https://pancake.ai/careers"}
CLEAN_EMPTY = {"ok": True, "complete": True, "error": None, "rows": [], "pages": 1, "killed": None}
GONE = {"ok": False, "complete": True, "rows": [], "pages": 0, "killed": None,
        "error": f"Traceback (most recent call last):\nRuntimeError: {CHANGED_MESSAGE}\n"}


@pytest.fixture
def daily(monkeypatch):
    finished = {}

    def finish_run(run_id, ok, **kw):
        finished.update(ok=ok, **kw)
        return None, False, ("success" if ok else "failed")

    monkeypatch.setattr(executor.store, "start_run", lambda cpc_id, seed_url: "run1")
    monkeypatch.setattr(executor.store, "update_run", lambda *a, **kw: None)
    monkeypatch.setattr(executor.store, "save_records", lambda good: len(good))
    monkeypatch.setattr(executor.store, "finish_run", finish_run)

    def run(result, no_openings=EVIDENCE, code="if doc.cssselect('.lp-crs-empty'): ..."):
        monkeypatch.setattr(executor, "run_scraper", lambda *a, **kw: result)
        art = {"cpc_id": "686794", "seed_url": EVIDENCE["url"], "code": code, "allow_hosts": [],
               "explorer_input": {"no_openings": no_openings}}
        return executor.run_once(art), finished
    return run


def test_statement_still_there_is_a_successful_run_with_no_jobs(daily):
    out, finished = daily(CLEAN_EMPTY)
    assert (out["status"], out["good"], out["reason"]) == ("success", 0, None)
    assert finished["ok"] is True and finished["error"] is None


def test_statement_gone_fails_with_its_own_reason(daily):
    out, finished = daily(GONE)
    assert (out["status"], out["reason"]) == ("failed", CHANGED_REASON)
    assert finished["reason"] == CHANGED_REASON


def test_any_other_error_on_a_no_openings_page_is_a_plain_failure(daily):
    out, _ = daily({**GONE, "error": "ConnectionError: timed out"})
    assert (out["status"], out["reason"]) == ("failed", None)


def test_a_normal_scraper_with_no_jobs_still_fails(daily):
    out, _ = daily(CLEAN_EMPTY, no_openings=None)
    assert (out["status"], out["reason"]) == ("failed", None)


def test_a_scraper_that_never_checks_the_statement_still_fails_on_no_jobs(daily):
    out, _ = daily(CLEAN_EMPTY, code="def scrape():\n    yield []")
    assert (out["status"], out["reason"]) == ("failed", None)
