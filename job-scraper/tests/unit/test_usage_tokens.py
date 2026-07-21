"""token accounting: usage.accumulate_token_details (defensive cached read) and cli token math."""
from types import SimpleNamespace
from job_scraper.usage import accumulate_token_details
from job_scraper.cli import _stage_total, _tokens


def _u(cached):
    return SimpleNamespace(input_tokens_details=SimpleNamespace(cached_tokens=cached))


def test_accumulate_adds_cached():
    usage = {"cached": 0}
    accumulate_token_details(usage, _u(100))
    accumulate_token_details(usage, _u(50))
    assert usage["cached"] == 150


def test_accumulate_handles_missing_details():
    usage = {"cached": 7}
    accumulate_token_details(usage, SimpleNamespace(input_tokens_details=None))
    accumulate_token_details(usage, _u(None))   # cached_tokens present but None
    assert usage["cached"] == 7


def test_stage_total():
    assert _stage_total({"input": 10, "output": 5}) == 15
    assert _stage_total(None) == 0
    assert _stage_total({}) == 0


def test_tokens_builds_total():
    rc = {"usage": {"input": 10, "output": 5}}
    gen = {"usage": {"input": 2, "output": 3}}
    t = _tokens(rc, gen)
    assert t["explore"] == rc["usage"]
    assert t["generate"] == gen["usage"]
    assert t["total"] == 20          # (10+5) + (2+3)


def test_tokens_handles_missing_usage():
    t = _tokens(None, None)
    assert t == {"explore": {}, "generate": {}, "total": 0}
