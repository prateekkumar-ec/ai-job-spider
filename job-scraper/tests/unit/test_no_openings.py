"""A page that states it has no openings: the explorer's evidence check and the generator's zero-row gate."""
import sys
import types

import pytest

from job_scraper.no_openings import CHANGED_MESSAGE, checks_statement, statement_problem as check_no_openings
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
    assert "is not in the page's server HTML" in _no_openings_problem(EVIDENCE, FINISH, SNAPS, [shell])[0]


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


JOBS_LD = ('<script type="application/ld+json">{"@context": "https://schema.org", '
           '"@type": "JobPosting", "title": "Engineer"}</script>')


def test_a_page_whose_structured_data_lists_jobs_is_not_evidence():
    page = PAGE.replace("</body>", JOBS_LD + "</body>")
    assert "JSON-LD" in check_no_openings(page, "None right now.", ".lp-crs-empty")


def test_a_message_hidden_only_on_small_screens_is_visible():
    for cls in ("lp-crs-empty hidden md:block", "lp-crs-empty d-none d-md-block"):
        page = PAGE.replace('class="lp-crs-empty"', f'class="{cls}"')
        assert check_no_openings(page, "None right now.", ".lp-crs-empty") is None


def test_selectors_the_scraper_cannot_run_are_rejected():
    assert "bad no_openings.selector" in check_no_openings(PAGE, "None right now.", 'p:-soup-contains("None")')


def test_an_xhtml_page_with_an_xml_declaration_is_read():
    assert check_no_openings('<?xml version="1.0" encoding="utf-8"?>' + PAGE, "None right now.", ".lp-crs-empty") is None


def test_explorer_rejects_job_data_in_any_non_html_capture_and_odd_total_hints():
    jobs = '{"jobs": [' + ", ".join(
        '{"title": "Engineer %d", "description": "Build things", "location": "Remote", '
        '"department": "R&D", "apply_url": "https://pancake.ai/j/%d"}' % (i, i) for i in range(3)) + "]}"
    api = {"url": URL + "/api", "method": "GET", "content_type": "text/plain", "response": jobs}
    assert "holds job data" in _no_openings_problem(EVIDENCE, FINISH, SNAPS, [DOC, api])[0]
    assert "also reports jobs" in _no_openings_problem(EVIDENCE, {**FINISH, "total_hint": "4"}, SNAPS, [DOC])[0]
    assert _no_openings_problem(EVIDENCE, {**FINISH, "total_hint": "unknown"}, SNAPS, [DOC]) == (None, URL)


def test_a_selector_written_escaped_in_the_code_still_counts():
    ev = {"text": "None right now.", "selector": "p.md\\:text-lg"}
    assert checks_statement(no_openings_scraper({**ev, "url": URL}), ev)


class _Resp:
    def __init__(self, status, text):
        self.status, self.text, self.ok = status, text, 200 <= status < 400


def _daily(monkeypatch, status, page):
    """Run the stored daily scraper against a fake fetch of the careers page."""
    hitweb = types.ModuleType("hitweb")
    hitweb.Web = lambda: types.SimpleNamespace(get=lambda url: _Resp(status, page))
    monkeypatch.setitem(sys.modules, "hitweb", hitweb)
    scope = {}
    exec(compile(no_openings_scraper({**EVIDENCE, "url": URL}), "scraper.py", "exec"), scope)
    return list(scope["scrape"]())


def test_daily_scraper_yields_nothing_while_the_statement_is_shown(monkeypatch):
    assert _daily(monkeypatch, 200, PAGE) == [[]]


@pytest.mark.parametrize("page", [
    PAGE.replace("None right now.", "We are hiring."),                                   # statement gone
    PAGE.replace('<p class="lp-crs-empty">', '<p class="lp-crs-empty" style="display:none">'),  # hidden
    PAGE.replace("</body>", JOBS_LD + "</body>"),                                        # jobs listed
])
def test_daily_scraper_reports_a_changed_page(monkeypatch, page):
    with pytest.raises(RuntimeError, match=CHANGED_MESSAGE):
        _daily(monkeypatch, 200, page)


def test_daily_scraper_reports_a_failed_fetch_as_a_plain_error(monkeypatch):
    with pytest.raises(RuntimeError) as err:
        _daily(monkeypatch, 403, "<html><body>Just a moment...</body></html>")
    assert "HTTP 403" in str(err.value) and CHANGED_MESSAGE not in str(err.value)
