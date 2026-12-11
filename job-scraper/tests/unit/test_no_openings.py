"""A page that states it has no openings: the explorer's evidence check and the generator's zero-row gate."""
from job_scraper.generate.netutils import check_no_openings
from job_scraper.generate.generator import accepts_empty, no_openings_scraper
from job_scraper.generate.explorer import _no_openings_problem

PAGE = """<html><body>
<nav><a href="/">Home</a><a href="/team">Team</a></nav>
<section class="roles"><h2>Open roles</h2>
  <p class="lp-crs-empty">None right now.  New roles land on this page first.</p>
</section>
<footer>Pancake &copy; 2026</footer>
</body></html>"""

EVIDENCE = {"text": "None right now. New roles land on this page first.", "selector": ".lp-crs-empty"}
CLEAN_EMPTY_RUN = {"ok": True, "complete": True, "error": None, "rows": [], "pages": 1}


def test_evidence_on_the_page_is_verified_ignoring_spacing_and_case():
    assert check_no_openings(PAGE, EVIDENCE["text"], EVIDENCE["selector"]) is None
    assert check_no_openings(PAGE, "NONE RIGHT NOW.", ".lp-crs-empty") is None


def test_text_that_is_not_on_the_page_is_rejected():
    why = check_no_openings(PAGE, "No open positions at this time", ".lp-crs-empty")
    assert "not in the page's server HTML" in why


def test_selector_that_matches_nothing_is_rejected():
    assert "matches nothing" in check_no_openings(PAGE, "None right now.", ".no-jobs")


def test_selector_must_match_only_the_element_with_the_text():
    assert "without the statement" in check_no_openings(PAGE, "None right now.", "nav")
    assert "without the statement" in check_no_openings(PAGE, "None right now.", "p, a")
    assert "without the statement" in check_no_openings(PAGE, "None right now.", "*")


def test_a_whole_page_selector_is_not_evidence():
    big = PAGE.replace("<footer>", "<div>" + "We build things. " * 40 + "</div><footer>")
    assert "large section" in check_no_openings(big, "None right now.", "body")


def test_too_short_or_missing_evidence_is_rejected():
    assert "at least" in check_no_openings(PAGE, "None", ".lp-crs-empty")
    assert "selector is required" in check_no_openings(PAGE, "None right now.", "")
    assert "server HTML" in check_no_openings(None, "None right now.", ".lp-crs-empty")
    assert "plain strings" in check_no_openings(PAGE, ["None right now."], ".lp-crs-empty")


def test_a_hidden_empty_state_next_to_real_jobs_is_not_evidence():
    page = PAGE.replace('<p class="lp-crs-empty">', '<ul><li><a href="/j/1">Engineer</a></li></ul>'
                        '<p class="lp-crs-empty" style="display: none">')
    assert "hidden" in check_no_openings(page, "None right now.", ".lp-crs-empty")
    page = PAGE.replace('<p class="lp-crs-empty">', '<p class="lp-crs-empty d-none">')
    assert "hidden" in check_no_openings(page, "None right now.", ".lp-crs-empty")


CODE = "if doc.cssselect('.lp-crs-empty'):\n    yield []\n    return"


def test_zero_rows_are_accepted_only_with_evidence_a_clean_run_and_the_selector_in_the_code():
    assert accepts_empty(CLEAN_EMPTY_RUN, EVIDENCE, CODE)
    assert not accepts_empty(CLEAN_EMPTY_RUN, None, CODE)                                  # no evidence
    assert not accepts_empty(CLEAN_EMPTY_RUN, EVIDENCE, "def scrape():\n    yield []")     # never checks it
    assert not accepts_empty({**CLEAN_EMPTY_RUN, "ok": False}, EVIDENCE, CODE)             # no result
    assert not accepts_empty({**CLEAN_EMPTY_RUN, "error": "KeyError"}, EVIDENCE, CODE)     # crashed
    assert not accepts_empty({**CLEAN_EMPTY_RUN, "complete": False}, EVIDENCE, CODE)       # killed
    assert not accepts_empty({**CLEAN_EMPTY_RUN, "rows": [{"job_title": "x"}]}, EVIDENCE, CODE)


URL = "https://pancake.ai/careers"
DOC = {"url": URL, "method": "GET", "content_type": "text/html; charset=utf-8", "response": PAGE}
SNAPS = {"listing": [{"page_url": URL + "#roles", "page_html": PAGE}]}
FINISH = {"per_job_detail_page": False, "no_openings": EVIDENCE}


def test_explorer_accepts_evidence_found_in_the_raw_page_it_saved():
    assert _no_openings_problem(EVIDENCE, FINISH, SNAPS, [DOC]) == (None, URL)


def test_explorer_checks_every_saved_listing_page_not_only_the_first():
    snaps = {"listing": [{"page_url": "https://jobs.example.com/x"}, *SNAPS["listing"]]}
    assert _no_openings_problem(EVIDENCE, FINISH, snaps, [DOC]) == (None, URL)


def test_explorer_rejects_evidence_that_only_the_browser_rendered():
    shell = {**DOC, "response": "<html><body><div id=app></div><script src=/a.js></script></body></html>"}
    assert "server HTML" in _no_openings_problem(EVIDENCE, FINISH, SNAPS, [shell])[0]


def test_explorer_rejects_a_finish_that_also_reports_jobs():
    for extra in ({"total_hint": 40}, {"per_job_detail_page": True}):
        assert "also reports jobs" in _no_openings_problem(EVIDENCE, {**FINISH, **extra}, SNAPS, [DOC])[0]
    with_detail = {**SNAPS, "job_detail": [{"page_url": URL + "/1"}]}
    assert "also reports jobs" in _no_openings_problem(EVIDENCE, FINISH, with_detail, [DOC])[0]
    assert "object" in _no_openings_problem("None right now.", FINISH, SNAPS, [DOC])[0]


def test_the_fixed_scraper_checks_the_verified_statement_and_compiles():
    code = no_openings_scraper({**EVIDENCE, "url": URL})
    compile(code, "scraper.py", "exec")
    assert URL in code and EVIDENCE["selector"] in code and "None right now." in code
    assert accepts_empty(CLEAN_EMPTY_RUN, EVIDENCE, code)
