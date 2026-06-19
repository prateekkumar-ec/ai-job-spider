"""Network-response helpers for the explorer's capture loop.

Stateless utilities for deciding which captured responses to keep and how to read them: the
content-type gate (KEEP_CT), junk/tracker host filter (junk/JUNK), cookie filtering
(useful_cookies), JSONP detection + unwrapping (is_jsonp_api/unwrap_jsonp), and "does this JSON
hold an array of objects" (find_array). Imported by explorer.py; nothing here imports back.
"""
import re
import json
from urllib.parse import urlparse
from bs4 import BeautifulSoup, Comment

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


def lean_html(html, max_chars=12000):
    # the ONE html trimmer (goto + inspect): drop scripts/styles/media, strip non-structural
    # attributes, collapse repeated siblings (keep 3), cap length — so structure + class
    # names + job text are visible regardless of where they sit. WE control the trimming;
    # tune it here for all sites.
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
    collapse(soup.body or soup)
    s = str(soup.body or soup)
    return s if len(s) <= max_chars else s[:max_chars] + f"<!-- +{len(s) - max_chars} more chars -->"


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
JS_DATA_MIN_HITS = 3   # distinct tokens that must appear INSIDE the array to call it job data


def js_data_array(js):
    # the largest array-of-objects literal IF it looks like a JOB DATASET: the data tokens must
    # appear INSIDE the array. framework/vendor bundles also carry module/config arrays and mention
    # words like "location" somewhere in 200KB of code — but those words are NOT inside the array.
    # checking the array (not the whole file) separates a real dataset from a bundle. None if not.
    arr = extract_js_array(js)
    if not arr:
        return None
    low = arr.lower()
    if sum(1 for t in JS_DATA_TOKENS if t in low) < JS_DATA_MIN_HITS:
        return None
    return arr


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
    if "javascript" in (ct or ""):  # data-bearing JS chunk — surface the embedded array, not raw JS
        arr = extract_js_array(body or "")
        return {"format": "js_embedded_data" if arr else "js",
                "items_excerpt": (arr or body or "")[:12000]}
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
    if not els:
        out["hint"] = ("0 matches — inspect_request this index to see the response's real "
                       "structure/classes, then use those.")
    return out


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


def blocked_reason(title, html):
    # Return a short reason string if this looks like a bot-challenge wall, else None.
    t = (title or "").strip().lower()
    if t and any(b in t for b in _BLOCK_TITLES):
        return f"bot-challenge wall (title: {title.strip()[:60]!r})"
    low = (html or "")[:8000].lower()
    for m in _BLOCK_MARKERS:
        if m in low:
            return f"bot-challenge wall (marker: {m})"
    return None

