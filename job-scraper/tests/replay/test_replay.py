"""Replay each recorded site offline and assert its output still matches the golden snapshot.

This suite is NOT part of the default `pytest` run (pyproject testpaths = tests/unit). Run it
explicitly:  uv run pytest tests/replay

A site appears here only once it has been recorded (cassette.json + snapshot.json present); a
scaffolded-but-unrecorded site is skipped. See record.py to record/refresh a site.
"""
import sys
import json
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

SITES = harness.sites_with_cassette()


@pytest.mark.skipif(not SITES, reason="no recorded cassettes yet — see tests/replay/record.py")
@pytest.mark.parametrize("site", SITES or [None], ids=[s.name for s in SITES] or ["none"])
def test_replay_matches_snapshot(site):
    code = (site / "scraper.py").read_text()
    meta = json.loads((site / "meta.json").read_text())
    cassette = harness.load_cassette(site / "cassette.json")

    rows = harness.run_scraper_offline(code, harness.replay_web_class(cassette))
    got = harness.as_golden(harness.normalize_rows(rows, meta))
    expected = json.loads((site / "snapshot.json").read_text())

    assert got == expected, (
        f"{site.name}: replay output drifted from the golden snapshot. A shared-code change "
        "(utility.js_objects / normalize / hitweb contract) altered a site that already worked. "
        "If the new output is actually correct, re-record with tests/replay/record.py.")
