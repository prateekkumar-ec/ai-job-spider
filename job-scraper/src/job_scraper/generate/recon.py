import os
import re
import json
from urllib.parse import urlparse
from collections import Counter
from playwright.sync_api import sync_playwright

JUNK = ("google", "analytics", "doubleclick", "facebook", "segment", "sentry",
        "hotjar", "optimizely", "fonts", "gstatic", "cookielaw", "recaptcha",
        "adservice", "tiktok", "linkedin.com/li", "twitter", "clarity", "px-cloud")

KEEP_CT = ("json", "html", "xml", "text/plain")
JOB_HINTS = ("job", "jobs", "career", "vacanc", "requisition", "position",
             "opening", "posting", "/p/", "detail")

USELESS_COOKIE_PREFIXES = (
    "_ga", "_gid", "_gat", "_gcl", "__hstc", "__hssrc", "__hssc", "hubspotutk",
    "messagesutk", "_fbp", "_uetsid", "_uetvid", "optanonconsent",
    "optanonalertboxclosed", "_clck", "_clsk", "amcv_", "s_cc", "s_sq", "mbox",
    "_pk_", "_hjsession", "_scid", "_pin_", "ajs_", "_vwo", "_dc_gtm")


def _base_domain(host):
    parts = (host or "").split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else (host or "")


def useful_cookies(cookies, host=None):
    base = _base_domain(host)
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


def _junk(host):
    h = (host or "").lower()
    return any(k in h for k in JUNK)


def _is_jsonp_api(url):
    # a JS-served response that is actually DATA, not a script bundle: JSONP (a callback= param,
    # the universal JSONP marker) or an api path ending .json/.jsonp. Lets us rescue these from
    # the content-type gate without keeping real .js framework bundles.
    p = urlparse(url)
    return ("callback=" in (p.query or "")) or bool(re.search(r"\.jsonp?$", p.path, re.I))


def _unwrap_jsonp(text):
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


def _find_array(obj, depth=0):
    if depth > 6:
        return False
    if isinstance(obj, list):
        return len(obj) >= 2 and any(isinstance(x, dict) for x in obj)
    if isinstance(obj, dict):
        return any(_find_array(v, depth + 1) for v in obj.values())
    return False


def _score(e):
    s = e["size"]
    if e["has_array"]:
        s *= 4
    if e["anchor_count"] >= 5:
        s += e["anchor_count"] * 200
    if any(k in e["url"].lower() for k in JOB_HINTS):
        s += 5000
    if e["method"] != "GET":
        s += 3000
    return s


def _job_links(page, base):
    hrefs = []
    for a in page.query_selector_all("a[href]"):
        h = a.get_attribute("href") or ""
        if any(k in h.lower() for k in JOB_HINTS) and len(h) > 8:
            hrefs.append(h)
    if not hrefs:
        return []
    prefixes = Counter("/".join(urlparse(h).path.split("/")[:3]) for h in hrefs)
    top = prefixes.most_common(1)[0][0]
    picked = [h for h in hrefs if "/".join(urlparse(h).path.split("/")[:3]) == top]
    out, seen = [], set()
    for h in picked:
        full = h if h.startswith("http") else base.rstrip("/") + "/" + h.lstrip("/")
        if full not in seen:
            seen.add(full)
            out.append(full)
    return out[:5]


def _click_more(page):
    sel = ("button, a[role=button], [class*=next], [class*=more], "
           "[class*=pagination] a, [aria-label*=next i], [aria-label*=more i]")
    clicked = 0
    for el in page.query_selector_all(sel):
        try:
            txt = (el.inner_text() or "").strip().lower()
        except Exception:
            txt = ""
        if any(k in txt for k in ("next", "more", "load", "show", "2")) and clicked < 3:
            try:
                el.click(timeout=2000)
                page.wait_for_timeout(2000)
                clicked += 1
            except Exception:
                pass
    return clicked


def recon(url, wait_ms=4000, scrolls=3):
    headless = os.environ.get("HEADLESS", "1") != "0"
    slow_mo = int(os.environ.get("SLOWMO", "0"))
    captured = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, slow_mo=slow_mo)
        ctx = browser.new_context()
        page = ctx.new_page()

        def on_response(resp):
            try:
                ct = resp.headers.get("content-type", "").lower()
                req = resp.request
                jsonp = _is_jsonp_api(req.url)
                if not any(k in ct for k in KEEP_CT) and not jsonp:
                    return  # real script/asset; JSONP data APIs are rescued by _is_jsonp_api
                host = urlparse(req.url).hostname
                if _junk(host):
                    return
                body = resp.text()
                if jsonp:  # ONLY unwrap when the url is a confirmed JSONP/api endpoint
                    body = _unwrap_jsonp(body)
                if len(body) < 120:
                    return
                has_array = False
                if "json" in ct or body.lstrip()[:1] in "{[":
                    try:
                        has_array = _find_array(json.loads(body))
                    except Exception:
                        pass
                captured.append({
                    "url": req.url,
                    "method": req.method,
                    "resource_type": req.resource_type,
                    "status": resp.status,
                    "request_headers": dict(req.headers),
                    "post_data": req.post_data,
                    "content_type": ct,
                    "size": len(body),
                    "has_array": has_array,
                    "anchor_count": body.lower().count("<a ") if "html" in ct else 0,
                    "sample": body[:8000],
                })
            except Exception:
                pass

        page.on("response", on_response)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(wait_ms)
        for _ in range(scrolls):
            page.mouse.wheel(0, 12000)
            page.wait_for_timeout(1200)
        _click_more(page)

        base = f"{urlparse(page.url).scheme}://{urlparse(page.url).hostname}"
        links = _job_links(page, base)
        html = page.content()[:6000]
        cookies = useful_cookies(ctx.cookies(), urlparse(url).hostname)
        final_url = page.url

        detail = None
        if links:
            try:
                before = len(captured)
                page.goto(links[0], wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                detail = {
                    "url": links[0],
                    "html_sample": page.content()[:8000],
                    "captured_requests": captured[before:],
                }
            except Exception:
                pass
        browser.close()

    captured.sort(key=_score, reverse=True)
    seen, endpoints = set(), []
    for e in captured:
        key = (e["method"], e["url"].split("?")[0])
        if key in seen:
            continue
        seen.add(key)
        endpoints.append(e)
        if len(endpoints) >= 12:
            break

    return {
        "seed_url": url,
        "final_url": final_url,
        "cookies": cookies,
        "job_links_found": links,
        "endpoints": endpoints,
        "detail_page": detail,
        "html_sample": html,
    }
