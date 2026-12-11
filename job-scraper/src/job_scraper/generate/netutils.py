"""Network-response helpers for the explorer's capture loop.

Stateless utilities for deciding which captured responses to keep and how to read them: the
content-type gate (KEEP_CT), junk/tracker host filter (junk/JUNK), cookie filtering
(useful_cookies), JSONP detection + unwrapping (is_jsonp_api/unwrap_jsonp), and "does this JSON
hold an array of objects" (find_array). Imported by explorer.py; nothing here imports back.
"""
import re
import json
import unicodedata
from urllib.parse import urlparse
from bs4 import BeautifulSoup, Comment
from lxml import html as lxml_html

JUNK = ("google", "analytics", "doubleclick", "facebook", "segment", "sentry",
        "hotjar", "optimizely", "fonts", "gstatic", "cookielaw", "recaptcha",
        "adservice", "tiktok", "linkedin.com/li", "twitter", "clarity", "px-cloud")

KEEP_CT = ("json", "html", "xml", "text/plain")

USELESS_COOKIE_PREFIXES = (
    "_ga", "_gid", "_gat", "_gcl", "__hstc", "__hssrc", "__hssc", "hubspotutk",
    "messagesutk", "_fbp", "_uetsid", "_uetvid", "optanonconsent",
    "optanonalertboxclosed", "_clck", "_clsk", "amcv_", "s_cc", "s_sq", "mbox",
    "_pk_", "_hjsession", "_scid", "_pin_", "ajs_", "_vwo", "_dc_gtm")


def base_domain(host):
    parts = (host or "").split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else (host or "")


def useful_cookies(cookies, host=None):
    base = base_domain(host)
    out = []
    for c in cookies or []:
        n = (c.get("name") or "").lower()
        if any(n.startswith(p) for p in USELESS_COOKIE_PREFIXES):
            continue
        dom = (c.get("domain") or "").lstrip(".").lower()
        if base and dom and not dom.endswith(base):
            continue
        out.append(c)
    return out


def junk(host):
    h = (host or "").lower()
    return any(k in h for k in JUNK)


def is_jsonp_api(url):
    # a JS-served response that is actually DATA, not a script bundle: JSONP (a callback= param,
    # the universal JSONP marker) or an api path ending .json/.jsonp. Lets us rescue these from
    # the content-type gate without keeping real .js framework bundles.
    p = urlparse(url)
    return ("callback=" in (p.query or "")) or bool(re.search(r"\.jsonp?$", p.path, re.I))


def unwrap_jsonp(text):
    # JSONP padding -> inner JSON: strip an optional /**/ prefix and the callbackName( ... )
    # wrapper. Returns the inner JSON ONLY if it parses; otherwise the text UNCHANGED (forgiving,
    # so a confirmed-JSONP response that isn't actually wrapped is never corrupted).
    if not text:
        return text
    s = text.strip()
    if s.startswith("/**/"):
        s = s[4:].lstrip()
    m = re.match(r"^[\w$.\[\]]+\s*\((.*)\)\s*;?\s*$", s, re.S)
    if not m:
        return text
    inner = m.group(1).strip()
    try:
        json.loads(inner)
        return inner
    except Exception:
        return text


def find_array(obj, depth=0):
    if depth > 6:
        return False
    if isinstance(obj, list):
        return len(obj) >= 2 and any(isinstance(x, dict) for x in obj)
    if isinstance(obj, dict):
        return any(find_array(v, depth + 1) for v in obj.values())
    return False


# --- response parsing (body views, lean-HTML, JSON trim, JS-embedded-data, bot-wall) ---
def _looks_html(s):
    # real markup, not a stray "<" — html.parser yields no Tag for plain text ("a < b"),
    # but a Tag for actual html. "<" pre-gate keeps us from parsing every plain string.
    return "<" in s and BeautifulSoup(s, "html.parser").find() is not None


def _trim_json(v):
    # recursively shrink a JSON value to a representative preview: arrays to their first few
    # items (+a count marker), all dict keys kept, plain strings clipped — and a string that
    # is actually HTML is run through the html trimmer (this is what lets us drop the old
    # "which field holds the jobs" guessing). So the WHOLE shape stays visible.
    if isinstance(v, dict):
        return {k: _trim_json(val) for k, val in v.items()}
    if isinstance(v, list):
        head = [_trim_json(x) for x in v[:3]]
        return head + [f"...(+{len(v) - 3} more)"] if len(v) > 3 else head
    if isinstance(v, str):
        if _looks_html(v):
            return lean_html(v)
        return v[:200] + f"…(+{len(v) - 200} more chars)" if len(v) > 200 else v
    return v


def lean_html(html, max_chars=12000, collapse_repeats=True):
    # the ONE html trimmer (goto + inspect + query zoom): drop scripts/styles/media, strip
    # non-structural attributes, collapse repeated siblings (keep 3), cap length — so structure +
    # class names + job text are visible regardless of where they sit. WE control the trimming;
    # tune it here for all sites. collapse_repeats=False keeps every child (the zoom into one
    # element, where repeated blocks are content, not a list).
    try:
        soup = BeautifulSoup(html or "", "lxml")
    except Exception:
        return (html or "")[:max_chars]
    for t in soup(["script", "style", "svg", "noscript", "iframe", "link", "meta", "head",
                   "img", "picture", "source", "canvas", "video", "audio", "template",
                   "br", "hr", "path"]):
        t.decompose()
    keep = {"class", "id", "href", "role", "aria-label", "type", "name", "rel"}
    for el in soup.find_all(True):
        el.attrs = {k: val for k, val in el.attrs.items() if k in keep}

    def collapse(tag):  # keep first 3 of each repeated tag+class group, flag the dropped rest
        seen, dropped = {}, {}
        for child in list(tag.find_all(recursive=False)):
            sig = (child.name, " ".join(child.get("class") or []))
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] > 3:
                child.decompose()
                dropped[sig] = dropped.get(sig, 0) + 1
            else:
                collapse(child)
        for (name, cls), n in dropped.items():
            tag.append(Comment(f" +{n} more {name}{('.' + '.'.join(cls.split())) if cls else ''} "))
    if collapse_repeats:
        collapse(soup.body or soup)
    s = str(soup.body or soup)
    return s if len(s) <= max_chars else s[:max_chars] + f"<!-- +{len(s) - max_chars} more chars -->"


_ZOOM_CHARS = 3000


def zoom_html(element_html):
    # the one element a query matched, as lean HTML with EVERY child kept, so a query on a
    # container shows what is inside it (e.g. job titles further down a content area that the
    # page view cut off or collapsed)
    return lean_html(element_html, max_chars=_ZOOM_CHARS, collapse_repeats=False)


def _match_bracket(s, start):
    # s[start] is '['. scan to its matching ']', tracking nested []{} and SKIPPING string literals
    # ('...', "...", `...`) with escapes, so braces inside strings don't break matching. -1 if none.
    depth, i, n, quote = 0, start, len(s), None
    while i < n:
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def extract_js_array(js):
    # find the LARGEST array-of-objects literal [{...},...] embedded in a JS chunk (the dataset is
    # usually the biggest one). best-effort: regex literals can throw off matching, so callers fall
    # back to a raw excerpt when this returns None.
    best, i = None, 0
    while True:
        start = js.find("[{", i)
        if start == -1:
            break
        end = _match_bracket(js, start)
        if end == -1:
            i = start + 1
            continue
        chunk = js[start:end + 1]
        if best is None or len(chunk) > len(best):
            best = chunk
        i = end + 1
    return best


JS_DATA_TOKENS = ("description", "responsibilities", "qualification", "requirements",
                  "department", "employment", "salary", "posted", "apply", "location")
JS_DATA_MIN_AVG_KEYS = 2   # avg job-specific KEYS per object an array must average to be job data


def iter_js_arrays(js):
    # yield EVERY [{...}] array-of-objects literal, in order. extract_js_array returns only the
    # LARGEST; but in a real bundle the job dataset is rarely the biggest array (a US-states map or a
    # legal corpus usually is), so the detector below must look at all of them.
    i = 0
    while True:
        start = js.find("[{", i)
        if start == -1:
            return
        end = _match_bracket(js, start)
        if end == -1:
            i = start + 1
            continue
        yield js[start:end + 1]
        i = end + 1


def _array_objects(arr):
    # split an array literal into its TOP-LEVEL object literals (nested objects/arrays stay whole
    # inside each), via the same quote-aware brace matcher used for arrays.
    out, i = [], arr.find("{")
    while i != -1:
        end = _match_bracket(arr, i)
        if end == -1:
            break
        out.append(arr[i:end + 1])
        i = arr.find("{", end + 1)
    return out


def _job_key_hits(obj):
    # how many distinct JS_DATA_TOKENS appear as an OBJECT KEY (`location:` / "location":) — KEYS,
    # not words in free text. A job record carries these as fields; prose that merely MENTIONS
    # "location"/"description" does not.
    return sum(1 for t in JS_DATA_TOKENS
               if re.search(r"""[,{\s"']""" + t + r"""["']?\s*:""", obj))


def _skip_string(s, i):
    # s[i] opens a string literal ('..', "..", `..`); return the index just past its closing quote. A
    # template literal's ${...} expressions are stepped over as code, so a quote or backtick inside
    # them does not end the template.
    q, i, n = s[i], i + 1, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == q:
            return i + 1
        if q == "`" and c == "$" and i + 1 < n and s[i + 1] == "{":
            i = _skip_code(s, i + 2, "}")
            continue
        i += 1
    return n


def _skip_code(s, i, close):
    # step over JS code from s[i] up to and including the `close` char that ends it at depth 0
    # (strings and nested brackets/parentheses are stepped over); return the index just past it.
    depth, n = 0, len(s)
    while i < n:
        c = s[i]
        if c in "\"'`":
            i = _skip_string(s, i)
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0 and c == close:
                return i + 1
            depth -= 1
        i += 1
    return n


def _top_level_entries(obj):
    # split an object literal "{...}" into its top-level entries: the raw text between its top-level
    # commas. Commas inside strings, brackets and parentheses (e.g. call arguments) are not split
    # points. Regex literals and comments are not recognised; minified data objects rarely hold them.
    entries, start, depth, i, n = [], 1, 0, 1, len(obj)
    while i < n:
        c = obj[i]
        if c in "\"'`":
            i = _skip_string(obj, i)
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:                         # the object's own closing brace
                entries.append(obj[start:i])
                return entries
            depth -= 1
        elif c == "," and depth == 0:
            entries.append(obj[start:i])
            start = i + 1
        i += 1
    entries.append(obj[start:])
    return entries


def _split_key(entry):
    # an entry's "key:" prefix and its value text; None for an entry without a plain key (shorthand,
    # spread, computed key, method), which is then clipped as a whole.
    i, n = 0, len(entry)
    while i < n:
        c = entry[i]
        if c in "\"'`":
            i = _skip_string(entry, i)
            continue
        if c == ":":
            return entry[:i + 1], entry[i + 1:]
        if c in "([{":
            return None
        i += 1
    return None


def _clip_text(text, cap):
    # keep the first `cap` source chars plus a "…(+N more chars)" marker (N = hidden source chars).
    # The cut never splits an escape sequence (\n, \", \xHH, \uXXXX, \u{...}): it moves to just before it.
    if len(text) <= cap:
        return text
    cut = cap
    b = text.rfind("\\", max(0, cut - 10), cut)
    if b != -1:
        run = 0
        while b - run >= 0 and text[b - run] == "\\":
            run += 1
        if run % 2 == 1:                            # the backslash at b starts an escape
            nxt = text[b + 1:b + 2]
            if text[b + 1:b + 3] == "u{":
                end = text.find("}", b) + 1 or len(text)
            else:
                end = b + {"u": 6, "x": 4}.get(nxt, 2)
            if end > cut:
                cut = b
    return text[:cut] + f"…(+{len(text) - cut} more chars)"


def _clip_object_values(obj, cap=200):
    # every top-level key of an object literal stays exactly as written; only a value whose raw text
    # is longer than `cap` is shortened (via _clip_text). Nested values stay raw text, not re-parsed,
    # and an object with no long value comes out byte-identical.
    if not obj.startswith("{"):
        return _clip_text(obj, cap)
    out = []
    for entry in _top_level_entries(obj):
        kv = _split_key(entry)
        out.append(kv[0] + _clip_text(kv[1], cap) if kv else _clip_text(entry, cap))
    return "{" + ",".join(out) + "}"


def _lean_array(arr, keep=2):
    # a lean view of one embedded array: its first `keep` objects then a "(+N more objects)" marker —
    # same idea as lean_html's sibling-collapse. Each object keeps every top-level key with long values
    # clipped (_clip_object_values), so the array's SHAPE (all its keys) and how many rows it holds
    # are shown without dumping a multi-KB dataset.
    objs = _array_objects(arr)
    if not objs:
        return arr[:300]
    try:
        head = [_clip_object_values(o) for o in objs[:keep]]
    except Exception:  # an odd object must never fail exploration: fall back to a plain 300-char cut
        head = [(o[:300] + "…" if len(o) > 300 else o) for o in objs[:keep]]
    more = f", …(+{len(objs) - keep} more objects)" if len(objs) > keep else ""
    return "[" + ", ".join(head) + more + "]"


def job_data_array(js):
    # find the embedded JOB DATASET. Scan ALL array literals and score each by the AVERAGE number of
    # job-specific KEYS per object. Averaging-per-object is what makes this robust: a big, diverse
    # array (a legal corpus, a changelog) that only MENTIONS job words across many entries averages
    # ~1 and is rejected, while an array whose EVERY object carries job fields (description/location/
    # department/…) averages high. Returns the best-scoring array at/above the threshold, else None.
    best, best_avg = None, 0.0
    for arr in iter_js_arrays(js):
        objs = _array_objects(arr)
        if not objs:
            continue
        avg = sum(_job_key_hits(o) for o in objs) / len(objs)
        if avg >= JS_DATA_MIN_AVG_KEYS and avg > best_avg:
            best, best_avg = arr, avg
    return best


def count_job_arrays(js):
    # how many embedded arrays look like a job dataset (same per-object key test as job_data_array).
    # used only to HINT the explorer how many job-like arrays a kept JS chunk carries.
    n = 0
    for arr in iter_js_arrays(js):
        objs = _array_objects(arr)
        if objs and sum(_job_key_hits(o) for o in objs) / len(objs) >= JS_DATA_MIN_AVG_KEYS:
            n += 1
    return n


def body_view(body, ct):
    # JSON -> trimmed JSON (whole shape; the LLM finds the jobs itself, and any html-valued
    # field is lean-trimmed by _trim_json); HTML -> lean html. No "which field is jobs" guess.
    # Sniff JSON by SHAPE too (not just ct), so an unwrapped JSONP body served as text/javascript
    # is still treated as JSON.
    if "json" in (ct or "") or (body or "").lstrip()[:1] in "{[":
        try:
            data = json.loads(body)
        except Exception:
            return {"format": "json?", "items_excerpt": body[:4000]}
        return {"format": "json", "items_excerpt": _trim_json(data)}
    if "javascript" in (ct or ""):  # data-bearing JS chunk: job_data_array already GATED it in; here
        # we lay out EVERY embedded array for the LLM to pick the jobs one (no heuristic guess of
        # which). Ranked most-job-like first so the real dataset is shown before any budget cut, and
        # the true array_count is surfaced so a cut is never silent.
        arrays = list(iter_js_arrays(body or ""))
        if not arrays:
            return {"format": "js", "items_excerpt": (body or "")[:12000]}
        scored = []
        for a in arrays:
            objs = _array_objects(a)
            avg = sum(_job_key_hits(o) for o in objs) / len(objs) if objs else 0
            scored.append((avg, a))
        scored.sort(key=lambda x: x[0], reverse=True)
        excerpts, used = [], 0
        for _, a in scored:
            if len(excerpts) >= 20 or used >= 11000:
                break
            ex = _lean_array(a)
            excerpts.append(ex)
            used += len(ex)
        return {"format": "js_embedded_data", "array_count": len(arrays),
                "shown": len(excerpts), "arrays_excerpt": excerpts,
                "note": (f"This JS chunk embeds {len(arrays)} array(s); {len(excerpts)} shown, "
                         "most job-like first. Pick the one that is the JOB LISTINGS and parse it.")}
    return {"format": "html", "items_excerpt": lean_html(body)}


def query_html(body, ct, selector, limit, index):
    # run a CSS selector against a CAPTURED response body (host-side, BeautifulSoup) —
    # for pages whose HTML was captured but won't open in the browser (redirects/iframes)
    html = body
    if "json" in (ct or ""):  # json-wrapped-html: pull the longest html-bearing field
        try:
            best = ""

            def scan(v):
                nonlocal best
                if isinstance(v, str):
                    if "<" in v and len(v) > len(best):
                        best = v
                elif isinstance(v, list):
                    for x in v:
                        scan(x)
                elif isinstance(v, dict):
                    for x in v.values():
                        scan(x)
            scan(json.loads(body))
            if best:
                html = best
        except Exception:
            pass
    try:
        els = BeautifulSoup(html, "lxml").select(selector)
    except Exception as ex:
        return {"selector": selector, "error": f"bad selector: {ex}"[:200]}
    out = {"selector": selector, "source": f"response#{index}", "count": len(els),
           "samples": [{"text": e.get_text(" ", strip=True)[:120],
                        "href": e.get("href"), "html": str(e)[:600]} for e in els[:limit]]}
    if len(els) == 1:
        out["inner"] = zoom_html(str(els[0]))
    if not els:
        out["hint"] = ("0 matches — inspect_request this index to see the response's real "
                       "structure/classes, then use those.")
    return out


NO_OPENINGS_MIN_TEXT = 6      # "None" alone is too generic to count as evidence
NO_OPENINGS_MAX_ELEMENT = 300  # the element is the empty-state message, not a whole section/page
HIDDEN_CLASSES = {"hidden", "d-none", "invisible", "sr-only", "is-hidden", "visually-hidden"}


def _norm_text(text):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip().casefold()


def _hidden(el):
    # the element or an ancestor is hidden in the server HTML (a template the page shows only
    # when its job list is empty, next to a list that has jobs)
    for node in [el, *el.parents]:
        attrs = getattr(node, "attrs", None) or {}
        style = re.sub(r"\s+", "", str(attrs.get("style", ""))).lower()
        if ("hidden" in attrs or str(attrs.get("aria-hidden", "")).lower() == "true"
                or "display:none" in style or "visibility:hidden" in style
                or HIDDEN_CLASSES & set(attrs.get("class") or [])):
            return True
    return False


def check_no_openings(raw_html, text, selector):
    """Verify the explorer's evidence that a page states it has no openings, on the page's raw
    server HTML (what a scraper fetches): `text` is on the page and every element `selector`
    matches is a small, visible element showing it. Returns None when verified, else the reason."""
    if not isinstance(text, str) or not isinstance(selector, str):
        return "no_openings needs text and selector as plain strings"
    want = _norm_text(text)
    if len(want) < NO_OPENINGS_MIN_TEXT:
        return f"no_openings.text must quote the page's statement (at least {NO_OPENINGS_MIN_TEXT} characters)"
    if not selector.strip():
        return "no_openings.selector is required: the element that shows the statement"
    if not raw_html:
        return ("the statement must be in the page's server HTML, which is what the scraper fetches; "
                "this page has none captured, or builds the message with JavaScript")
    soup = BeautifulSoup(raw_html, "lxml")
    if want not in _norm_text(soup.get_text(" ")):
        return (f"the text {text!r} is not in the page's server HTML; copy it exactly from the page "
                "(a message built by JavaScript does not count)")
    try:
        els = soup.select(selector)
    except Exception as ex:
        return f"bad no_openings.selector: {ex}"[:200]
    if not els:
        return f"no_openings.selector {selector!r} matches nothing in the page's server HTML"
    if any(want not in _norm_text(e.get_text(" ")) for e in els):
        return (f"{selector!r} also matches elements without the statement; use a selector that "
                "matches only the element showing it")
    if any(len(_norm_text(e.get_text(" "))) > NO_OPENINGS_MAX_ELEMENT for e in els):
        return (f"{selector!r} matches a large section, not the statement itself; use the selector "
                "of the element that shows the no-openings message")
    if any(_hidden(e) for e in els):
        return f"the element {selector!r} is hidden on the page, so it is not what visitors see"
    return None


def ld_from_html(html):
    if not html:
        return []
    out = re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                     html, re.S | re.I)
    return [s.strip() for s in out if s.strip()][:3]


# Anti-bot interstitials (Cloudflare / Akamai / PerimeterX / DataDome / Imperva). A headless browser
# routinely trips these JS/Turnstile challenges and CANNOT pass them — the page never becomes the real
# site, so its HTML is useless for recon and every further step is wasted. We detect it so the explorer
# can BAIL fast (abort) instead of looping. NOTE: the browserless scraper uses curl_cffi browser
# impersonation, which often DOES pass these — so a block here means "this browser recon can't proceed",
# not necessarily "the site is unscrapeable".
_BLOCK_TITLES = ("just a moment", "attention required", "access denied", "checking your browser",
                 "pardon our interruption", "you have been blocked", "verifying you are human",
                 "one moment", "one more step", "please wait")
_BLOCK_MARKERS = ("cf-browser-verification", "challenge-platform", "_cf_chl_opt", "cf_chl_",
                  "/cdn-cgi/challenge", "cf-turnstile", "px-captcha", "/_px/", "datadome",
                  "geo.captcha-delivery.com", "perimeterx", "_incapsula_", "incap_ses",
                  "enable javascript and cookies to continue")


_THIN_TEXT, _THIN_LINKS = 1000, 5   # a challenge page: under 1000 chars of visible text and under 5 links


def _is_thin(html):
    # little visible text and almost no links: the shape of every real challenge page. HTML that
    # cannot be parsed counts as thin, so a marker on it still reports a wall.
    try:
        doc = lxml_html.fromstring(html or "<html/>")
        for el in doc.xpath("//script|//style|//noscript|//template"):
            el.drop_tree()
        text_len = len(re.sub(r"\s+", " ", doc.text_content()).strip())
        return text_len < _THIN_TEXT and len(doc.xpath("//a[@href]")) < _THIN_LINKS
    except Exception:
        return True


def blocked_reason(title, html):
    # Return a short reason string if this looks like a bot-challenge wall, else None. A challenge
    # TITLE is conclusive. A MARKER alone is not: some (e.g. Cloudflare's challenge-platform beacon)
    # are also injected into ordinary pages, so a marker counts only when the page is thin.
    t = (title or "").strip().lower()
    if t and any(b in t for b in _BLOCK_TITLES):
        return f"bot-challenge wall (title: {title.strip()[:60]!r})"
    low = (html or "")[:8000].lower()
    marker = next((m for m in _BLOCK_MARKERS if m in low), None)
    if marker and _is_thin(html):
        return f"bot-challenge wall (marker: {marker})"
    return None

