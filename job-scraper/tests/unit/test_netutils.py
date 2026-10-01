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


# --- JS object shortening (the js_embedded_data view) --------------------------------------------
def test_clip_object_values_keeps_keys_after_a_long_value():
    # a long early value must not hide the keys after it (the vulcan.ai case: whatYouDo etc.)
    obj = '{id:"a",description:`' + "x" * 500 + '`,whatYouDo:["one","two"],niceToHave:["n"]}'
    out = N._clip_object_values(obj)
    assert out == ('{id:"a",description:`' + "x" * 199 + '…(+302 more chars),'
                   'whatYouDo:["one","two"],niceToHave:["n"]}')


def test_clip_object_values_leaves_short_objects_byte_identical():
    for src in ('{id:1, t:"a],[b", x:[1, 2,], y:{z:[]}}',          # brackets/commas inside a string
                '{a:t("x","y"),b:new Date(1,2),c:1}',               # commas inside call arguments
                '{a:`x${f(`y`, "}")}z`,b:1}',                        # backtick/brace inside ${...}
                '{"quoted key": 1, [k]: 2, ...rest, m(){return 1}}'):
        assert N._clip_object_values(src) == src


def test_clip_object_values_never_drops_a_key_behind_a_call():
    obj = '{a:t("x","y"),b:"' + "z" * 300 + '",c:3}'
    out = N._clip_object_values(obj)
    assert out.startswith('{a:t("x","y"),b:"') and out.endswith(',c:3}')


def test_clip_text_never_splits_an_escape():
    for esc in ("\\u00e9", "\\xE9", "\\n", '\\"', "\\u{1F600}"):
        text = '"' + "x" * 197 + esc + "y" * 50 + '"'
        out = N._clip_text(text, 200)
        assert out.startswith('"' + "x" * 197) and "…(+" in out
        kept = out[:out.index("…(+")]
        assert kept == '"' + "x" * 197 + esc or kept == '"' + "x" * 197   # the escape is whole or out


def test_lean_array_falls_back_to_a_plain_cut_instead_of_raising():
    # template literals nested hundreds deep exhaust the recursion limit in the clipper; the view
    # must still come back (as a plain 300-char cut) rather than fail exploration
    deep = '[{a:' + '`${' * 600 + '1' + '}`' * 600 + ',b:1}]'
    out = N._lean_array(deep)
    assert out.startswith('[{a:`${') and len(out) <= 305


def test_body_view_js_shows_every_key_of_the_shown_objects():
    js = ('var jobs=[{id:"a",title:"Eng",location:"SF",description:"' + "y" * 400 + '",'
          'requirements:["r1","r2"],department:"Engineering"},'
          '{id:"b",title:"PM",location:"NYC",description:"plan",requirements:["r"],department:"Product"}];')
    ex = N.body_view(js, "application/javascript")["arrays_excerpt"][0]
    for key in ("id", "title", "location", "description", "requirements", "department"):
        assert key + ":" in ex
    assert "more chars)" in ex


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


def test_blocked_reason_ignores_a_marker_on_a_real_page():
    # Cloudflare injects its challenge-platform beacon into ordinary pages (the ats.rippling.com
    # case): with real content and links around it, it is not a wall
    beacon = '<head><script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></head>'
    jobs = "".join(f'<a href="/jobs/{i}">Clinical Research Associate {i} — Remote, full-time</a>'
                   for i in range(30))
    assert N.blocked_reason("Alto Neuroscience, Inc.", f"<html>{beacon}<body>{jobs}</body></html>") is None


def test_blocked_reason_keeps_a_marker_on_a_thin_page():
    page = ('<html><head><script>window._cf_chl_opt={}</script></head>'
            '<body><p>Verifying you are human. This may take a few seconds.</p></body></html>')
    assert "_cf_chl_opt" in (N.blocked_reason("", page) or "")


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


def test_lean_html_can_keep_every_repeated_child():
    html = "<body><div id='post'>" + "".join(f"<p class='x'>para {i}</p>" for i in range(5)) + "</div></body>"
    assert "para 4" not in N.lean_html(html)
    assert "para 4" in N.lean_html(html, collapse_repeats=False)


# the nelsonco shape: the second job's title sits inside the container's 5th repeated block, past
# what a collapsed view shows
_POST = ("<html><body><script>var a = 1;</script><div id='post'>"
         "<span><strong>First Job</strong></span>"
         + "".join(f"<div class='x1'><div>paragraph {i}</div></div>" for i in range(4))
         + "<div class='x1'><div>Equal opportunity.<span><strong>Second Job</strong></span>duties"
         "</div></div></div></body></html>")


def test_query_html_zooms_into_a_single_match():
    one = N.query_html(_POST, "text/html", "#post", 5, 0)
    assert one["count"] == 1
    assert "First Job" in one["inner"] and "Second Job" in one["inner"]
    assert "var a" not in one["inner"]                      # trimmed like the page view


def test_query_html_adds_no_zoom_for_several_matches():
    many = N.query_html(_POST, "text/html", "#post strong", 5, 0)
    assert many["count"] == 2 and "inner" not in many


def test_zoom_html_is_capped():
    big = "<div id='c'>" + "".join(f"<p>{'word ' * 40}{i}</p>" for i in range(100)) + "</div>"
    z = N.zoom_html(big)
    assert len(z) <= 3000 + 40 and z.endswith("more chars -->")


def test_lean_html_drops_scripts_and_collapses_repeats():
    html = ("<html><body><script>evil()</script>"
            + "".join(f'<div class="job">{c}</div>' for c in "ABCD")
            + "</body></html>")
    out = N.lean_html(html)
    assert "evil()" not in out and "script" not in out
    assert "more div.job" in out          # 4 repeated siblings -> keep 3, flag "+1 more"
