"""storage gate: a row is kept only if it has BOTH a non-empty title and description (after
HTML/whitespace cleaning). This is what the generator's onboard gate relies on (0 survive ->
reject), and what the executor uses to drop bad rows."""
from job_scraper.normalize import normalize, to_job


def test_valid_row_survives():
    good, dropped = normalize([{"job_title": "Eng", "job_description": "do things"}], "cpc")
    assert dropped == 0 and len(good) == 1


def test_missing_description_dropped():
    good, dropped = normalize([{"job_title": "Eng", "job_description": None}], "cpc")
    assert good == [] and dropped == 1


def test_missing_title_dropped():
    good, dropped = normalize([{"job_title": "", "job_description": "d"}], "cpc")
    assert good == [] and dropped == 1


def test_html_only_description_collapses_and_drops():
    # cleaning runs BEFORE the required check, so a description that is only markup -> "" -> dropped
    good, dropped = normalize([{"job_title": "Eng", "job_description": "<br><span></span>"}], "cpc")
    assert good == [] and dropped == 1


def test_all_drop_is_the_onboard_gate_signal():
    # the generator rejects a finalize when NONE survive; mixed batch -> partial survival
    rows = [{"job_title": "A", "job_description": None},
            {"job_title": "B", "job_description": "real"}]
    good, dropped = normalize(rows, "cpc")
    assert len(good) == 1 and dropped == 1


def test_numbers_coerced_to_str():
    # JSON APIs return ints for job_id; coercion keeps the row instead of dropping it
    job = to_job({"job_title": "Eng", "job_description": "d", "job_id": 12345}, "cpc")
    assert job["job"]["job_id"] == "12345"


def test_non_dict_rows_dropped():
    good, dropped = normalize(["not a dict", None, 42], "cpc")
    assert good == [] and dropped == 3
