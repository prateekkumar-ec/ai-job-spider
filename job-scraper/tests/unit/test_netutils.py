"""deterministic response-parsing helpers in generate/netutils.py."""
from job_scraper.generate import netutils as N


# --- JS-embedded data extraction ---------------------------------------------------------------
def test_extract_js_array_picks_largest():
    js = 'var x=[{"a":1}]; var y=[{"b":2},{"c":3}];'
    out = N.extract_js_array(js)
    assert '"b"' in out and '"c"' in out and '"a"' not in out


def test_extract_js_array_skips_brackets_in_strings():
    src = '[{"k":"a]b"}]'                 # the ] inside the string must not end the array early
    assert N.extract_js_array(src) == src


def test_extract_js_array_none_when_absent():
    assert N.extract_js_array("var x = 5;") is None


# a minified-bundle-shaped string (unquoted keys) with THREE arrays: a big non-job map, a changelog
# whose TEXT mentions job words, and the real (smaller) jobs array. Mirrors the vulcan.ai case.
BUNDLE = (
    'var s=[{id:"MA",name:"Massachusetts",d:"m 956 153 -0.29 0.19 0 0.29 long path data here"},'
    '{id:"CA",name:"California",d:"m 12 34 56 78 90 more and more svg path coordinates padding"},'
    '{id:"NY",name:"New York",d:"m 99 88 77 66 55 44 33 22 11 padding to be the largest array"}];'
    'var log=[{title:"Release 1",intro:"improved location handling, added apply flow and salary"},'
    '{title:"Release 2",intro:"description and requirements tweaks across the board"}];'
    'var jobs=[{id:"a",title:"Eng",department:"Engineering",location:"SF",description:"build"},'
    '{id:"b",title:"PM",department:"Product",location:"NYC",description:"plan"}];'
)


def test_job_data_array_picks_job_array_not_largest():
    out = N.job_data_array(BUNDLE)
    assert out and "Eng" in out and "department" in out   # the jobs array
    assert "Massachusetts" not in out                      # NOT the bigger states map
    assert "Release" not in out                            # NOT the changelog


def test_job_data_array_rejects_substring_only_mentions():
    # an array whose TEXT mentions job words but has NONE as object keys -> not job data
    only_text = ('[{title:"x",intro:"location apply salary description requirements employment here"},'
                 '{title:"y",intro:"posted department qualification responsibilities text"}]')
    assert N.job_data_array(only_text) is None


def test_job_data_array_keeps_clean_job_array():
    job = '[{"title":"x","description":"d","salary":"1","location":"NYC"}]'  # 3 job KEYS -> kept
    assert N.job_data_array(job) == job


def test_job_data_array_none_when_no_arrays():
    assert N.job_data_array('[{"id":1},{"id":2}]') is None
    assert N.job_data_array("var x = 5;") is None


def test_count_job_arrays():
    assert N.count_job_arrays(BUNDLE) == 1          # only the jobs array qualifies (states/log don't)
    assert N.count_job_arrays('var x=[{id:1},{id:2}];') == 0


def test_body_view_js_lists_all_arrays():
    v = N.body_view(BUNDLE, "application/javascript")
    assert v["format"] == "js_embedded_data"
    assert v["array_count"] == 3                             # true total surfaced
    assert any("Eng" in e for e in v["arrays_excerpt"])      # jobs array present
    assert "department" in v["arrays_excerpt"][0]            # most job-like shown FIRST


# --- find_array ---------------------------------------------------------------------------------
def test_find_array():
    assert N.find_array([{"a": 1}, {"b": 2}]) is True
    assert N.find_array({"data": [{"a": 1}, {"b": 2}]}) is True
    assert N.find_array([{"a": 1}]) is False        # needs >= 2
    assert N.find_array([1, 2, 3]) is False          # no dicts


# --- JSONP --------------------------------------------------------------------------------------
def test_is_jsonp_api():
    assert N.is_jsonp_api("https://x.com/api?callback=foo")
    assert N.is_jsonp_api("https://x.com/data.json")
    assert N.is_jsonp_api("https://x.com/d.jsonp")
    assert not N.is_jsonp_api("https://x.com/app.js")


def test_unwrap_jsonp():
    assert N.unwrap_jsonp('cb({"a":1})') == '{"a":1}'
    assert N.unwrap_jsonp('/**/cb([1,2])') == '[1,2]'
    assert N.unwrap_jsonp("plain text") == "plain text"      # not jsonp -> unchanged
    assert N.unwrap_jsonp("cb(not json)") == "cb(not json)"  # wrapped but invalid -> unchanged


# --- body_view ----------------------------------------------------------------------------------
def test_body_view_json():
    v = N.body_view('{"jobs":[{"a":1}]}', "application/json")
    assert v["format"] == "json"


def test_body_view_html():
    assert N.body_view("<div>hi</div>", "text/html")["format"] == "html"


def test_body_view_js_embedded():
    js = 'window.__DATA__=[{"description":"d","salary":"1","location":"x"}]'
    assert N.body_view(js, "application/javascript")["format"] == "js_embedded_data"


# --- JSON-LD extraction -------------------------------------------------------------------------
def test_ld_from_html():
    html = '<script type="application/ld+json">{"@type":"JobPosting"}</script>'
    assert N.ld_from_html(html) == ['{"@type":"JobPosting"}']
    assert N.ld_from_html("<div>none</div>") == []


# --- bot-wall detection -------------------------------------------------------------------------
def test_blocked_reason():
    assert N.blocked_reason("Just a moment...", "") is not None
    assert N.blocked_reason("", "<div>datadome-check</div>") is not None
    assert N.blocked_reason("Careers", "<div>ok</div>") is None


# --- misc gates ---------------------------------------------------------------------------------
def test_base_domain():
    assert N.base_domain("jobs.acme.com") == "acme.com"
    assert N.base_domain("acme.com") == "acme.com"
    assert N.base_domain("localhost") == "localhost"


def test_junk():
    assert N.junk("www.google-analytics.com") is True
    assert N.junk("careers.acme.com") is False


def test_useful_cookies_filters_trackers_and_cross_domain():
    cookies = [{"name": "_ga", "domain": ".acme.com"},
               {"name": "session", "domain": ".acme.com"},
               {"name": "x", "domain": ".other.com"}]
    out = N.useful_cookies(cookies, host="careers.acme.com")
    assert [c["name"] for c in out] == ["session"]


def test_lean_html_drops_scripts_and_collapses_repeats():
    html = ("<html><body><script>evil()</script>"
            + "".join(f'<div class="job">{c}</div>' for c in "ABCD")
            + "</body></html>")
    out = N.lean_html(html)
    assert "evil()" not in out and "script" not in out
    assert "more div.job" in out          # 4 repeated siblings -> keep 3, flag "+1 more"
