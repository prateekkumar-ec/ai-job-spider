"""Record a site's cassette + golden snapshot from the LIVE site (online, run once).

    uv run --with requests --with curl_cffi python tests/replay/record.py vulcan

Runs sites/<name>/scraper.py against the real network through a recording Web, then writes:
  sites/<name>/cassette.json   every request it made (method, url, GET params, POST body) -> response
  sites/<name>/snapshot.json   the normalized jobs that run produced (the golden to lock in)

Re-run this only when the site genuinely changed and you've confirmed the new output is correct —
it OVERWRITES the golden. Day-to-day development never runs this; it runs test_replay.py (offline).
"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402


def main(name):
    site = harness.sites_dir() / name
    if not (site / "scraper.py").exists():
        sys.exit(f"no such site: {site} (expected scraper.py + meta.json)")
    code = (site / "scraper.py").read_text()
    meta = json.loads((site / "meta.json").read_text())

    recorder = harness.Recorder()
    rows = harness.run_scraper_offline(code, harness.recording_web_class(recorder))
    jobs = harness.normalize_rows(rows, meta)
    if not jobs:
        sys.exit("recorded 0 jobs — refusing to write an empty golden; check the site/code first.")

    (site / "cassette.json").write_text(json.dumps(recorder.entries, indent=2) + "\n")
    (site / "snapshot.json").write_text(
        json.dumps(harness.as_golden(jobs), indent=2, sort_keys=True) + "\n")
    print(f"[record] {name}: {len(recorder.entries)} response(s), {len(jobs)} job(s) -> {site}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python tests/replay/record.py <site-name>")
    main(sys.argv[1])
