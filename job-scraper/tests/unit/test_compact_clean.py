"""value sanitation (_clean / _clean_html) and lean-doc pruning (_is_empty/_compact)."""
from job_scraper.normalize import _clean, _clean_html, _has_text, _is_empty, _compact


# --- _clean (still flattens every field EXCEPT the description) ----------------------------------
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


# --- _clean_html (description-only: keep source HTML formatting, deny-list sanitize) -------------
def test_clean_html_keeps_structure():
    # bullets and paragraphs must survive so Getro can render them
    assert _clean_html("<ul><li>Build</li><li>Ship</li></ul>") == "<ul><li>Build</li><li>Ship</li></ul>"
    assert _clean_html("<p>We do:</p><ul><li>a</li></ul>") == "<p>We do:</p><ul><li>a</li></ul>"


def test_clean_html_removes_dangerous_subtrees():
    # scripts/styles/media/chrome are deleted entirely (with their content)
    out = _clean_html('<div><p>Hi</p><script>alert(1)</script><style>.x{}</style></div>')
    assert out == "<div><p>Hi</p></div>"
    assert "script" not in out and "style" not in out


def test_clean_html_strips_only_on_handlers_keeps_other_attrs():
    # deny-list: on* handlers dropped; every other tag/attr kept as-is (no allow-list)
    out = _clean_html('<p onclick="evil()">See <a href="/x" class="y" target="_blank">here</a></p>')
    assert out == '<p>See <a href="/x" class="y" target="_blank">here</a></p>'


def test_clean_html_keeps_non_structural_tags():
    # tables, divs, spans (with their attrs) are preserved — we do not have Getro's tag allow-list
    assert _clean_html('<table><tr><td colspan="2">A</td></tr></table>') \
        == '<table><tr><td colspan="2">A</td></tr></table>'
    assert _clean_html('<span style="color:red">x</span>') == '<span style="color:red">x</span>'


def test_clean_html_plain_text_passthrough():
    # a plain-text (JSON API) description is just whitespace-normalized, no tags added
    assert _clean_html("line one\n\nline two") == "line one line two"


def test_clean_html_leaves_non_strings():
    assert _clean_html(None) is None
    assert _clean_html(123) == 123


# --- _has_text (drives the drop-invariant for HTML-only descriptions) ----------------------------
def test_has_text():
    assert _has_text("<p>real</p>") is True
    assert _has_text("plain") is True
    assert _has_text("<br><span></span>") is False   # HTML with no visible text
    assert _has_text("") is False
    assert _has_text("   ") is False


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
