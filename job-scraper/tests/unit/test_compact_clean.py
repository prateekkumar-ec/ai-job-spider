"""value sanitation (_clean) and lean-doc pruning (_is_empty/_compact)."""
from job_scraper.normalize import _clean, _is_empty, _compact


# --- _clean -------------------------------------------------------------------------------------
def test_clean_strips_html_and_collapses_ws():
    assert _clean("<p>Hello   <b>world</b></p>") == "Hello world"


def test_clean_collapses_plain_whitespace():
    assert _clean("  a\n\n  b\t c ") == "a b c"


def test_clean_recurses_lists_and_dicts():
    assert _clean(["<i>x</i>", "  y "]) == ["x", "y"]
    assert _clean({"k": "<b>v</b>"}) == {"k": "v"}


def test_clean_leaves_non_strings():
    assert _clean(123) == 123
    assert _clean(None) is None


# --- _is_empty ----------------------------------------------------------------------------------
def test_is_empty_true_cases():
    assert all(_is_empty(v) for v in (None, "", {}, []))


def test_is_empty_false_cases():
    # 0 and False are real values, not "empty" — they must be kept
    assert not any(_is_empty(v) for v in (0, False, "x", [1], {"a": 1}))


# --- _compact -----------------------------------------------------------------------------------
def test_compact_prunes_nested_empties():
    out = _compact({
        "a": None, "b": "", "c": {"d": None}, "e": {"f": "v"},
        "g": [None, "", "x"], "h": 0,
    })
    assert out == {"e": {"f": "v"}, "g": ["x"], "h": 0}


def test_compact_drops_all_null_object_keeps_partial():
    assert _compact({"nested": {"value": None, "min": None}}) == {}
    assert _compact({"location": {"name": "SF"}}) == {"location": {"name": "SF"}}
