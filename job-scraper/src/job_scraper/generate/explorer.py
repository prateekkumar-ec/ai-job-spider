import os
import re
import json
import time
from collections import Counter
from urllib.parse import urlparse
from bs4 import BeautifulSoup, Comment
from openai import OpenAI
from playwright.sync_api import sync_playwright
from job_scraper.generate.recon import (KEEP_CT, _junk, _find_array, useful_cookies,
                      _is_jsonp_api, _unwrap_jsonp)

MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o")
LOG_NET = os.environ.get("LOG_NET", "1") != "0"
DUMP = os.environ.get("DUMP", "1") != "0"  # echo the FULL content fed to the llm per tool call
OBSERVE_TAG = "__OBSERVE__"  # marks observe snapshots so stale ones can be elided (latest-only)
PAGE_TAG = "__PAGE__"        # marks goto's lean-HTML payload, same latest-only elision

SYSTEM = """You are a web reconnaissance agent driving a real browser to discover
how one website serves its job listings, starting from only a base URL.

YOUR TASK: produce a PLAN backed by EVIDENCE for a separate code-generation agent that
builds the scraper (you do not write it). It only sees what you report, so every value —
the call the jobs come from, its shape, the selector, the page size, how pagination
advances, the detail pages — must be something you ACTUALLY observed, never a guess. A
guessed param/selector/field becomes a broken scraper.

You are AUTONOMOUS — there is NO human to talk to. NEVER ask questions or for confirmation
("Would you like…", "Shall I…"); no one will answer. Every turn, ACT by calling a tool (or
finish); don't narrate a plan and wait. Repeating the same tool call won't change anything —
do something different.

If goto returns "blocked" (an anti-bot/Cloudflare challenge wall), the headless browser
CANNOT pass it and its HTML is useless — try at most ONE alternative URL/host, then call
abort(cause=...). Do NOT loop on goto or finish against a wall: you cannot finish without a
real job detail page, so retrying finish on an inaccessible site only burns steps. abort is
ONLY for a genuinely inaccessible site — a reachable site is always finished, never aborted.

On EVERY tool call set "reason" to a short first-person narration of what you just
observed and what you are about to do, e.g. "Looks like the home page, looking for a
careers link", "Counting the real job cards to see how many a page holds", "No job
API on the detail page, I'll parse the HTML directly".

Your eyes and hands on the page:
- goto(url): navigate AND get the page back as TRIMMED HTML — its real structure with
  the actual class names, repeated siblings collapsed, noise removed. READ it to learn
  the real selectors instead of guessing.
- observe(): the current page's structure — url, title, headings, and every
  interactive element with a stable `ref`. To click reliably, use click(ref=N) with a
  ref observe() gave you.
- query(selector): run a CSS selector against the LIVE DOM and get the match COUNT
  plus a few sample elements. Use the real classes/hrefs you SAW in the goto HTML; do
  not guess names. READ the samples — a match is NOT proof; confirm they hold real job
  TITLES/data. Pass index=N to run the selector on a CAPTURED response's HTML instead of
  the live page.
- save_page(kind, calls=[index]): SNAPSHOT this page for the generator once you've
  concluded what it is — records the page (url+html) and the captured call(s) carrying its
  jobs. kind='listing' (snapshot page 1, then each next page you confirm) or 'job_detail'.
  calls = the call that actually RETURNS THE JOB ARRAY, not an unrelated side request;
  omit when the jobs are in the page itself.
- goto/click/scroll return "triggered_requests"; inspect_request(index) shows a
  captured request's full response shape and item_count.

Never goto an API/data request in the browser — you already have its response captured;
read it with inspect_request and query(selector, index=N). Only goto real pages, and move
through the site via its links and buttons. If a page is an empty shell (listing inside an
iframe), the live DOM/query show nothing — the jobs are in a captured call; inspect_request
the captured requests to find them.

Cookie/consent banners are dismissed automatically after every goto.

Work through it:
1. goto the seed URL and read the returned HTML: home or already a listing? If home,
   goto the careers/jobs path.
2. Find where the jobs REALLY are: read the goto HTML / query() for real job TITLES, AND
   inspect_request the captured calls for a response that holds them. Decide data_source
   from whichever truly carries the jobs (you must SEE real titles, not just a class/field
   match). The scraper has no browser, so if it's a call it must be one you can page by
   changing params/payload. Then save_page('listing', calls=[index]) — calls = the call
   that returns the job array (omit if jobs are in the page itself).
3. Confirm pagination FROM EVIDENCE. Advance the listing (click the real next/advance
   control — not an ellipsis/jump — or scroll). BEFORE clicking a 'next', confirm from its
   class + parent/context that it pages the JOB LIST; a 'Next' whose context is an unrelated
   widget (slider/carousel/gallery) is NOT it — if that's the only one, there's no such
   pager. An advance fires SEVERAL requests; the
   right one is the SAME endpoint as your page-1 call returning the NEXT items —
   inspect_request THAT one (its index is in triggered_requests), ignore unrelated side
   requests, and do NOT re-inspect the page-1 call (captures are immutable). Compare it to
   page-1 to see which param/field advances and by how much, then save_page('listing',
   calls=[that_index]) for page 2. When there are many pages you MUST advance AGAIN and
   save page 3: the param rule can be NON-OBVIOUS (not a simple +N), so one transition
   (1->2) is not enough to infer it — two transitions (1->2->3) are. Do NOT extrapolate
   the rule from a single step. If advancing returns the SAME items, or one call already
   returns everything (item_count), it is a SINGLE FULL CALL: no pagination — one snapshot.
   Do NOT goto a raw href — advance via the control.
4. inspect_request the listing response: JSON, HTML, or JSON whose field holds an HTML
   string? Read item_count and WHERE the items are (which field / which selector).
   Which fields does each listing item already give?
5. TITLE and DESCRIPTION are REQUIRED for every job. Title is usually in the listing; the
   DESCRIPTION almost always lives ONLY on a job's own page. Open a job via a CONTENT control
   — its title / "view" / "read more" — NOT "Apply"/"Sign in"/"Login"/"Create account", which
   lead to an ATS auth wall with no description. After goto, READ the HTML it returns and
   CONFIRM the actual job description text is present BEFORE you call
   save_page('job_detail', calls=[...]) (calls = the per-job data request if any, else omit).
   If that page has NO description — a login/sign-in form, an empty/iframe shell, or the wrong
   page — do NOT save it; go back and reach the description another way: the title link, an
   in-page "read more"/expander on the card (it may expand in place, no navigation), or a
   different link. save_page('job_detail') ONLY once you SEE the description in the page. Open
   a couple to compare which fields the detail adds. Do NOT conclude the listing is sufficient
   unless the listing response ITSELF contains the full description.

Then call finish: report the `items_selector` you VERIFIED with query() and the `plan`
(see its description for what it must cover). Do not finish until you have confirmed,
by counting and comparing pages, how many jobs there are and how to page through them."""


CONSENT_SELECTORS = (
    "#onetrust-accept-btn-handler",
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
    "#CybotCookiebotDialogBodyButtonAccept",
    "#truste-consent-button",
    ".osano-cm-accept-all",
    "#hs-eu-confirmation-button",
    "#cookie-consent-accept-button",
)
CONSENT_TEXTS = (
    "Accept all cookies", "Accept All Cookies", "Accept all", "Allow all cookies",
    "Allow all", "Allow cookies", "Accept cookies", "I accept", "I agree",
    "Accept", "Allow", "Agree", "Got it", "Okay", "OK",
)


def _dismiss_consent(page):
    for sel in CONSENT_SELECTORS:
        try:
            el = page.locator(sel).first
            if el.count() and el.is_visible():
                el.click(timeout=2000)
                page.wait_for_timeout(700)
                return sel
        except Exception:
            pass
    low = [t.lower() for t in CONSENT_TEXTS]
    try:
        els = page.query_selector_all("button, a, [role=button], input[type=button], input[type=submit]")
    except Exception:
        els = []
    for el in els:
        try:
            if not el.is_visible():
                continue
            txt = (el.inner_text() or el.get_attribute("value") or "").strip().lower()
            if txt and len(txt) <= 40 and any(txt == t or txt.startswith(t) for t in low):
                el.click(timeout=2000)
                page.wait_for_timeout(700)
                return f"text:{txt[:30]}"
        except Exception:
            pass
    return None


OVERLAY_SELECTORS = (
    "[aria-modal='true']",
    "[role='dialog']",
    ".modal.show",
    ".modal.in",
)
CLOSE_SELECTORS = (
    "[aria-label='Close' i]",
    "[data-dismiss='modal']",
    "[data-bs-dismiss='modal']",
    "button.close",
    ".modal-header .close",
    ".close",
)
CLOSE_TEXTS = (
    "No thanks", "No, thanks", "Not now", "Maybe later", "Skip", "Dismiss",
    "Close", "×", "✕", "✖",
)


def _dismiss_overlay(page):
    # a blocking modal/pop-up (newsletter, job-alert, exit-intent) can appear AFTER load — on
    # a timer or exit-intent — and intercept clicks. Close it the way a human would: its
    # close/cross button, else an explicit "No thanks/Close" control, else Escape. Scoped to a
    # VISIBLE dialog so we never touch page content; clear proactively, no LLM in the loop.
    try:
        modal = None
        for sel in OVERLAY_SELECTORS:
            el = page.locator(sel).first
            if el.count() and el.is_visible():
                modal = el
                break
        if modal is None:
            return None
    except Exception:
        return None
    try:
        label = (modal.get_attribute("aria-label") or "").strip()
        if not label:
            h = modal.locator("h1,h2").first
            label = (h.inner_text(timeout=500) if h.count() else "").strip()
        label = (label or "dialog")[:60]
    except Exception:
        label = "dialog"
    for sel in CLOSE_SELECTORS:
        try:
            btn = modal.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=2000)
                page.wait_for_timeout(500)
                return f"{label} (via {sel})"
        except Exception:
            pass
    low = [t.lower() for t in CLOSE_TEXTS]
    try:
        els = modal.locator("button, a, [role=button]").all()
    except Exception:
        els = []
    for el in els:
        try:
            if not el.is_visible():
                continue
            txt = (el.inner_text() or el.get_attribute("aria-label") or "").strip().lower()
            if txt and len(txt) <= 20 and any(txt == t or txt.startswith(t) for t in low):
                el.click(timeout=2000)
                page.wait_for_timeout(500)
                return f"{label} (via text:{txt[:20]})"
        except Exception:
            pass
    try:  # last resort — Escape closes most modals
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
        if not (modal.count() and modal.is_visible()):
            return f"{label} (via Escape)"
    except Exception:
        pass
    return None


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
            return _lean_html(v)
        return v[:200] + f"…(+{len(v) - 200} more chars)" if len(v) > 200 else v
    return v


def _lean_html(html, max_chars=12000):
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


def _body_view(body, ct):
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
    return {"format": "html", "items_excerpt": _lean_html(body)}


def _query_html(body, ct, selector, limit, index):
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


def _ld_from_html(html):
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


def _blocked_reason(title, html):
    # Return a short reason string if this looks like a bot-challenge wall, else None.
    t = (title or "").strip().lower()
    if t and any(b in t for b in _BLOCK_TITLES):
        return f"bot-challenge wall (title: {title.strip()[:60]!r})"
    low = (html or "")[:8000].lower()
    for m in _BLOCK_MARKERS:
        if m in low:
            return f"bot-challenge wall (marker: {m})"
    return None


def _build_tools_and_handlers(page, ctx, captured, nav, snapshots, req_seq, seq):
    def entry_view(e, i):
        return {"index": i, "method": e["method"], "url": e["url"][:120],
                "ct": e["content_type"].split(";")[0], "status": e["status"],
                "size": e["size"], "array": e["has_array"],
                "anchors": e["anchor_count"], "has_body": bool(e["post_data"])}

    def _since(start):
        # attribute by request START (seq), not capture order: a slow XHR dispatched by THIS action
        # but completing during a LATER one still belongs HERE, and the later action won't steal it.
        return [entry_view(e, i) for i, e in enumerate(captured) if e.get("seq", 0) > start]

    def _reqs(start):
        # what an action reports: the requests it captured PLUS how many are STILL in-flight. So
        # "0 reqs, 1 pending" = a request WAS triggered but is slow (wait / re-observe / inspect it
        # once it lands), while "0 reqs, 0 pending" = nothing fired (likely client-side rendering).
        tr = _since(start)
        out = {"triggered_requests": tr, "pending_requests": len(req_seq)}
        if not tr and req_seq:
            out["requests_note"] = ("a request is still IN-FLIGHT (slow) — it WAS triggered; "
                "inspect_request/observe once it lands or re-run this action. Do NOT conclude this "
                "control does nothing. (If pending stays 0 with 0 reqs, it is client-side, no fetch.)")
        return out

    def _settle(idle=0.6, max_wait=8.0, grace=1.0):
        # after an action, wait until the network is genuinely IDLE (no in-flight requests) for
        # `idle`s — so a SLOW request still pending (e.g. a jobs API that responds AFTER fast
        # sibling calls) finishes and is captured before we report triggered_requests. The `grace`
        # window is the key fix for the click-then-scroll race: a click's XHR often fires a BEAT
        # LATER (debounce / microtask / latency), so we refuse to call it "idle" until grace has
        # elapsed — otherwise we'd snapshot 0 reqs before the request even starts and the next
        # action would capture it. Capped at max_wait (a long-poll won't hang us).
        deadline = time.time() + max_wait
        t0 = time.time()
        idle_since = None
        while time.time() < deadline:
            page.wait_for_timeout(150)
            if req_seq:  # requests still in-flight (req_seq holds started-but-not-finished)
                idle_since = None
                continue
            if time.time() - t0 < grace:  # still in grace — the request may not have fired yet
                continue
            if idle_since is None:
                idle_since = time.time()
            elif time.time() - idle_since >= idle:
                break

    def goto(url):
        start = seq["n"]
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
        dismissed = _dismiss_consent(page)  # consent banners appear on navigation; clear proactively
        if dismissed:
            print(f"[consent] dismissed via {dismissed}")
        overlay = _dismiss_overlay(page)  # a modal/pop-up may already be up
        if overlay:
            print(f"[overlay] dismissed {overlay}")
        nav.append(f"goto {url}")
        try:
            content = page.content()
        except Exception:
            content = ""
        title = page.title()
        res = {"ok": True, "url": page.url, "title": title, "dismissed": dismissed,
               "dismissed_overlay": overlay,
               "html": _lean_html(content, max_chars=16000),
               "html_full_length": len(content),
               **_reqs(start)}
        blocked = _blocked_reason(title, content)
        if blocked:
            res["blocked"] = blocked
            res["blocked_note"] = (
                "This is an anti-bot challenge wall, NOT the real site — a headless browser cannot "
                "pass it, so this HTML is useless for recon. Try at most ONE alternative (a "
                "different careers URL/host). If the wall persists, call abort(cause=...) NOW — do "
                "NOT keep retrying goto/finish, that only wastes steps.")
        return res

    def _show(el, mode):
        try:
            d = el.evaluate(
                "e => ({tag:e.tagName, text:(e.innerText||e.value||'').trim().slice(0,80),"
                " href:e.getAttribute('href'), cls:e.className})")
            print(f"[click:{mode}] <{d['tag']}> {d['text']!r} "
                  f"href={d['href']} class={(d['cls'] or '')[:60]}")
            el.evaluate("e => { e.style.outline='3px solid red';"
                        " e.scrollIntoView({block:'center'}); }")
            page.wait_for_timeout(800)
            el.evaluate("e => e.style.outline=''")
        except Exception:
            pass

    match_js = r"""
    (q) => {
      const base = q.selector || 'a,button,[role=button],input[type=submit],input[type=button]';
      let els = Array.from(document.querySelectorAll(base));
      const t = (q.text||'').trim().toLowerCase();
      if (t && !q.selector) els = els.filter(e => (
        (e.innerText||'')+' '+(e.getAttribute('aria-label')||'')+' '+(e.value||'')
      ).toLowerCase().includes(t));
      document.querySelectorAll('[data-ok-cand]').forEach(e => e.removeAttribute('data-ok-cand'));
      const clsOf = el => (el && el.className ? el.className.toString().trim().replace(/\s+/g,'.') : '');
      return els.slice(0,12).map((e,i) => {
        e.setAttribute('data-ok-cand', i);
        const r = e.getBoundingClientRect();
        const p = e.parentElement;
        return {index:i, tag:e.tagName, text:(e.innerText||e.value||'').trim().slice(0,60),
                href:e.getAttribute('href'), aria:e.getAttribute('aria-label'),
                cls:clsOf(e).slice(0,80),
                parent:(p ? (p.tagName.toLowerCase()+(clsOf(p)?'.'+clsOf(p):'')) : '').slice(0,100),
                context:(p ? (p.innerText||'') : '').trim().replace(/\s+/g,' ').slice(0,100),
                visible: !!(r.width||r.height) && getComputedStyle(e).visibility!=='hidden'};
      });
    }
    """

    def _do_click(el, start, old, label):
        try:
            if el.is_visible():
                _show(el, "visible"); el.click(timeout=4000); method = "visible"
            else:
                _show(el, "native"); el.evaluate("e => e.click()"); method = "native"
        except Exception as e:
            return {"ok": False, "error": str(e)[:200], "url": page.url}
        _settle()  # let slow/late XHRs (e.g. a delayed jobs API) finish capturing
        nav.append(f"click {label} ({method}) -> {page.url}")
        return {"ok": True, "method": method, "url": page.url,
                "url_changed": page.url != old, "title": page.title(),
                **_reqs(start)}

    def click(text=None, selector=None, index=None, ref=None):
        old = page.url
        start = seq["n"]
        cleared = _dismiss_overlay(page)  # a pop-up may have appeared since the last action — clear it first
        if cleared:
            print(f"[overlay] dismissed {cleared}")
        if ref is not None:  # click an element observe() handed us — most reliable
            el = page.locator(f'[data-ok-ref="{ref}"]').first
            if not el.count():
                return {"ok": False, "error": f"no element with ref {ref}; call observe() first",
                        "url": page.url}
            res = _do_click(el, start, old, f"ref={ref}")
            if cleared:
                res["dismissed_overlay"] = cleared
            return res
        cands = page.evaluate(match_js, {"text": text, "selector": selector})
        if not cands:
            return {"ok": False, "error": "no element matched", "url": page.url,
                    "url_changed": False, **_reqs(start)}
        if index is None and len(cands) > 1:
            return {"ok": False, "need_choice": True, "candidates": cands,
                    "note": "multiple elements matched — call click again with index=N for "
                            "the exact one. Judge each by its text/href/class AND its "
                            "parent/context to pick the one that performs the action you "
                            "intend; some matches are decoys, in-page jumps, or unrelated "
                            "widgets (e.g. a slider/carousel 'Next'), not the real control."}
        idx = index or 0
        if not (0 <= idx < len(cands)):
            return {"ok": False, "error": f"index {idx} out of range 0..{len(cands)-1}",
                    "candidates": cands, "url": page.url}
        el = page.locator(f'[data-ok-cand="{idx}"]').first
        try:
            if el.is_visible():
                _show(el, "visible"); el.click(timeout=4000); method = "visible"
            else:
                # fire the element's OWN click() for CSS-hidden controls a human can click
                _show(el, "native"); el.evaluate("e => e.click()"); method = "native"
        except Exception as e:
            return {"ok": False, "error": str(e)[:200], "candidates": cands, "url": page.url}
        _settle()  # let slow/late XHRs (e.g. a delayed jobs API) finish capturing
        nav.append(f"click {selector or text}#{idx} ({method}) -> {page.url}")
        res = {"ok": True, "method": method, "clicked": cands[idx], "url": page.url,
               "url_changed": page.url != old, "title": page.title(),
               **_reqs(start), "candidates": cands}
        if cleared:
            res["dismissed_overlay"] = cleared
        return res

    def type_text(selector, text):
        try:
            page.fill(selector, text, timeout=4000)
            nav.append(f"type {selector}={text}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def press(key):
        start = seq["n"]
        try:
            page.keyboard.press(key)
            _settle()  # a keypress (e.g. Enter) can fire a slow search/listing XHR
            nav.append(f"press {key}")
            return {"ok": True, "url": page.url, **_reqs(start)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def scroll(times=3):
        start = seq["n"]
        for _ in range(min(times, 6)):
            page.mouse.wheel(0, 12000)
            page.wait_for_timeout(1000)
        _settle()  # lazy-load XHRs can arrive after the scroll settles
        return {"ok": True, **_reqs(start)}

    def get_links(contains=None):
        def scan():
            out, seen = [], set()
            for a in page.query_selector_all("a[href]"):
                h = a.get_attribute("href") or ""
                t = (a.inner_text() or "").strip()[:60]
                if not h or h in seen:
                    continue
                if contains and contains.lower() not in (h + " " + t).lower():
                    continue
                seen.add(h)
                out.append({"text": t, "href": h[:160]})
                if len(out) >= 60:
                    break
            return out
        # scan, dismiss any pop-up, scan again until two CONSECUTIVE reads AGREE — same race-free
        # stabilization as observe(), so a modal can't pollute the links or block the next click.
        cleared = prev = cur = None
        for _ in range(3):
            cur = scan()
            if cur == prev:
                break
            prev = cur
            c = _dismiss_overlay(page)
            if c:
                cleared = c
                print(f"[overlay] dismissed {cleared}")
        res = {"count": len(cur), "links": cur}
        if cleared:
            res["dismissed_overlay"] = cleared
        return res

    def save_page(kind, calls=None):
        # the model SNAPSHOTS a page once it has concluded what it is: the browser page
        # (url + html) AND the captured request indexes that carried its job data. Each
        # snapshot is the complete page+network bundle; ordered listing snapshots = pages.
        idxs = [i for i in (calls or []) if isinstance(i, int) and 0 <= i < len(captured)]
        try:
            html = page.content()
        except Exception:
            html = None
        key = kind if kind in ("listing", "job_detail") else "other"
        snapshots.setdefault(key, []).append(
            {"page_url": page.url, "page_html": html, "calls": idxs})
        return {"saved": True, "kind": kind, "url": page.url, "calls": idxs,
                "listing_snapshots": len(snapshots.get("listing", [])),
                "detail_snapshots": len(snapshots.get("job_detail", []))}

    inspected = set()
    zero_q = {"n": 0}  # consecutive 0-match live queries — break the selector-guessing loop

    def inspect_request(index):
        if not (0 <= index < len(captured)):
            return {"error": "bad index"}
        e = captured[index]
        if index in inspected:  # immutable capture — already in context; do NOT re-send the body
            return {"method": e["method"], "url": e["url"], "status": e["status"],
                    "note": "already inspected — the response is identical (not re-sent). To "
                            "confirm pagination, inspect the NEW call from your latest advance's "
                            "triggered_requests (a DIFFERENT index), not a prior one."}
        inspected.add(index)
        out = {"method": e["method"], "url": e["url"], "status": e["status"],
               "content_type": e["content_type"], "request_headers": e["request_headers"],
               "post_data": e["post_data"], "size": e["size"]}
        out.update(_body_view(e["response"], e["content_type"]))
        return out

    observe_js = r"""
    () => {
      const vis = e => { const r=e.getBoundingClientRect();
        const s=getComputedStyle(e);
        return !!(r.width||r.height) && s.visibility!=='hidden' && s.display!=='none'; };
      const heads = Array.from(document.querySelectorAll('h1,h2,h3')).filter(vis).slice(0,30)
        .map(e=>({level:+e.tagName[1], text:(e.innerText||'').trim().slice(0,100)}))
        .filter(h=>h.text);
      document.querySelectorAll('[data-ok-ref]').forEach(e=>e.removeAttribute('data-ok-ref'));
      // group by role + PARENT container (the parent lives in the DOM, not the output): a run of
      // >5 identical siblings (e.g. 100+ filter-facet checkboxes) is collapsed to the first 5 +
      // a count, so it can't starve the budget. Heterogeneous controls and groups of <=5 (where
      // pagination could hide) are kept in FULL. Parent keeps job links (results) and page
      // buttons (pagination) in separate groups, so pagination is never trimmed by accident.
      const sig = e => (e.getAttribute('role')||e.tagName.toLowerCase()) + '|'
        + (e.parentElement ? e.parentElement.tagName + '.' + (e.parentElement.className||'') : '');
      const raw = Array.from(document.querySelectorAll(
        'a[href],button,[role=button],[role=link],input,select,textarea')).filter(vis);
      const counts = {};
      raw.forEach(e => { const s=sig(e); counts[s]=(counts[s]||0)+1; });
      const KEEP=5, CAP=160, seen={}, marked={}, elements=[]; let ref=0;
      const mk = e => { e.setAttribute('data-ok-ref', ref);
        const o = {ref, role:(e.getAttribute('role')||e.tagName.toLowerCase()),
          name:(e.innerText||e.getAttribute('aria-label')||e.value||
                e.getAttribute('placeholder')||'').trim().slice(0,80),
          href:e.getAttribute('href')}; ref++; return o; };
      for (const e of raw) {
        const s = sig(e);
        if (counts[s] > KEEP) {                       // repetitive group → keep 5, then one marker
          seen[s] = (seen[s]||0)+1;
          if (seen[s] <= KEEP) elements.push(mk(e));
          else if (!marked[s]) { marked[s]=true;
            elements.push({role:(e.getAttribute('role')||e.tagName.toLowerCase()),
                           collapsed:'+'+(counts[s]-KEEP)+' more similar'}); }
        } else elements.push(mk(e));                  // heterogeneous / <=5 → keep all
        if (elements.length >= CAP) break;
      }
      const out = {url:location.href, title:document.title, headings:heads, elements};
      // Pagination is sometimes built from NON-semantic <span>/<div> made clickable ONLY by JS: no
      // href, no role, no tabindex — the handler is attached via addEventListener, which is invisible
      // to the DOM and to the scan above. A human only knows they're clickable because they're STYLED
      // that way, so we key on that same signal — cursor:pointer — and collect the TOP of each pointer
      // region (the control itself, not its inner icon) that ALSO looks like a pager (a page number,
      // an arrow glyph, or a pager-ish class/aria). These are GUESSES that MIGHT be the pager; the
      // model must click(ref=N) and verify by the result. We skip anything already ref'd by the scan
      // above, and give each guess its OWN ref — so a ref is NEVER in both lists.
      const clsOf = el => (el && el.className && el.className.toString) ? el.className.toString() : '';
      const pagerWord = /pag(e|inat)|pager|next|prev|previous/i;
      const pagerLike = e => {
        const t = (e.innerText||'').trim();
        if (t && t.length <= 4 && (/^\d{1,4}$/.test(t) || /^[‹›«»<>←→]$/.test(t))) return true; // "2","›"
        return pagerWord.test(clsOf(e)) || pagerWord.test(e.getAttribute('aria-label')||'');
      };
      const maybe = [];
      for (const e of document.querySelectorAll('a,button,span,div,li')) {
        if (maybe.length >= 25) break;
        if (e.getAttribute('data-ok-ref') !== null) continue;          // already shown above — no dup ref
        if (e.matches('a[href],button,[role=button],[role=link],input,select,textarea')) continue; // semantic = the scan's job
        let s; try { s = getComputedStyle(e); } catch(_) { continue; }
        if (s.cursor !== 'pointer' || s.visibility==='hidden' || s.display==='none') continue;
        const r = e.getBoundingClientRect(); if (!(r.width||r.height)) continue;
        let ps; try { ps = e.parentElement ? getComputedStyle(e.parentElement) : null; } catch(_) { ps = null; }
        if (ps && ps.cursor === 'pointer') continue;                   // inner part of a bigger control
        if (!pagerLike(e)) continue;                                   // doesn't look like a pager item
        e.setAttribute('data-ok-ref', ref);
        const c = clsOf(e).toLowerCase();
        maybe.push({ref, tag:e.tagName.toLowerCase(), text:(e.innerText||'').trim().slice(0,20),
                    cls:clsOf(e).slice(0,70), aria:e.getAttribute('aria-label'),
                    disabled: c.includes('disabl') || e.getAttribute('aria-disabled')==='true'});
        ref++;
      }
      if (maybe.length) {
        out.maybe_pagination_note = "GUESS: these are NOT links/buttons — they are <span>/<div> " +
          "styled clickable (cursor:pointer) that LOOK like pagination items (page number / arrow / " +
          "pager class), likely wired by JS so the normal scan can't confirm them. They MIGHT be the " +
          "pager. Try click(ref=N) on the 'next' one and VERIFY by the triggered request / changed " +
          "items; if nothing changes, they are not it.";
        out.maybe_pagination = maybe;
      }
      return out;
    }
    """

    query_js = """
    (q) => {
      let els;
      try { els = Array.from(document.querySelectorAll(q.selector)); }
      catch(err){ return {selector:q.selector, error:'bad selector: '+err.message}; }
      const samples = els.slice(0, q.limit||5).map(e=>({
        text:(e.innerText||'').trim().slice(0,120),
        href:(e.getAttribute&&e.getAttribute('href'))||null,
        html:e.outerHTML.slice(0,600)}));
      return {selector:q.selector, count:els.length, samples};
    }
    """

    def observe():
        # a pop-up can appear on a timer mid-call; read, dismiss any overlay, read again, and
        # repeat until two CONSECUTIVE reads AGREE — then nothing interfered and observe is
        # crystal clear (no race: we confirm stability rather than hope we closed it in time).
        cleared = None
        prev = cur = None
        for _ in range(3):
            try:
                cur = page.evaluate(observe_js)
            except Exception as e:
                return {"error": str(e)[:200], "url": page.url}
            if cur == prev:
                break
            prev = cur
            c = _dismiss_overlay(page)
            if c:
                cleared = c
                print(f"[overlay] dismissed {cleared}")
        if cleared and isinstance(cur, dict):
            cur["dismissed_overlay"] = cleared
        return cur

    def query(selector, limit=5, index=None):
        if index is not None:  # query a captured response's HTML instead of the live page
            if not (0 <= index < len(captured)):
                return {"selector": selector, "error": f"bad index {index}"}
            e = captured[index]
            body = e.get("response") or ""
            if "json" in (e["content_type"] or "") and "<" not in body:
                return {"index": index, "error": "this response is pure JSON — CSS selectors "
                        "do NOT apply. Read its structure from inspect_request (items_excerpt "
                        "shows the array field). A JSON listing needs no items_selector."}
            return _query_html(body, e["content_type"], selector, limit, index)
        try:
            r = page.evaluate(query_js, {"selector": selector, "limit": limit})
            if isinstance(r, dict) and "error" not in r:
                if r.get("count") == 0:
                    zero_q["n"] += 1
                    if zero_q["n"] >= 3:
                        r["hint"] = ("STOP guessing selectors — repeated 0 matches. Pagination "
                                     "params (page/offset/limit) live in the network CALL, NOT "
                                     "as page hrefs, so querying for them finds nothing. To "
                                     "advance: observe() and CLICK the next/Load More control, "
                                     "then inspect the NEW request. If there is no such control, "
                                     "conclude SINGLE-PAGE and finish.")
                    else:
                        r["hint"] = ("0 matches — don't guess class names. Re-read the goto HTML "
                                     "and use real classes/hrefs you can SEE there.")
                else:
                    zero_q["n"] = 0  # got matches — clear the streak
            return r
        except Exception as e:
            return {"error": str(e)[:200], "selector": selector}

    handlers = {"goto": goto, "click": click, "type": type_text, "press": press,
                "scroll": scroll, "get_links": get_links, "save_page": save_page,
                "inspect_request": inspect_request, "observe": observe, "query": query}

    def fn(name, desc, props, req):
        props = {**props, "reason": {"type": "string",
                 "description": "First-person narration of what you observe now and "
                 "what you are about to do, e.g. 'Looks like the home page, looking "
                 "for a careers link'."}}
        return {"type": "function", "function": {"name": name, "description": desc,
                "parameters": {"type": "object", "properties": props,
                               "required": req + ["reason"]}}}

    tools = [
        fn("goto", "Navigate to a URL and get the page back as TRIMMED HTML — scripts/"
           "styles/media removed, structural attributes kept, repeated siblings collapsed — "
           "so you can SEE its real structure and class names to find the job-item selector.",
           {"url": {"type": "string"}}, ["url"]),
        fn("click", "Click an element. BEST: click(ref=N) using a ref from observe() — "
           "most reliable. Else click by visible text or CSS selector; if more than one "
           "element matches, this returns 'candidates' (index/href/aria/text/class/"
           "visible) and does NOT click — inspect them and call click again with index=N "
           "to pick the exact one. A successful text/selector click also returns the "
           "candidate list so you can retry a different index if the result was wrong.",
           {"ref": {"type": "integer", "description": "ref of an element from observe() — "
                    "the most reliable way to click."},
            "text": {"type": "string"}, "selector": {"type": "string"},
            "index": {"type": "integer", "description": "Which matched candidate to click "
                      "(from a prior candidates list). Omit on the first call."}}, []),
        fn("observe", "See the current page structure: url, title, headings, and every "
           "interactive element with a stable `ref`. Use click(ref=N) to act on one. "
           "Call before clicking or whenever you need to know what is on the page. When "
           "pagination is built from non-link JS controls the normal scan can't see, observe "
           "may also add `maybe_pagination` — GUESSED pager controls (cursor:pointer spans that "
           "look like page numbers/arrows), each with its own ref; try click(ref=N) and verify "
           "by the result.", {}, []),
        fn("query", "Run a CSS selector against the LIVE DOM; returns the match COUNT plus "
           "a few sample elements (text/href/html). Use it to find and COUNT the real job "
           "items and to tell featured/recommended widgets apart from the regular list. "
           "Pass index=N to run the selector on a CAPTURED response's HTML (from "
           "triggered_requests) instead of the live page.",
           {"selector": {"type": "string"},
            "limit": {"type": "integer", "description": "max sample elements (default 5)"},
            "index": {"type": "integer", "description": "captured request index — query its "
                      "HTML response instead of the live page"}},
           ["selector"]),
        fn("type", "Fill an input selected by CSS selector.",
           {"selector": {"type": "string"}, "text": {"type": "string"}}, ["selector", "text"]),
        fn("press", "Press a keyboard key (e.g. Enter).", {"key": {"type": "string"}}, ["key"]),
        fn("scroll", "Scroll down to trigger lazy loads.", {"times": {"type": "integer"}}, []),
        fn("get_links", "List anchor texts+hrefs on the page, optionally filtered.",
           {"contains": {"type": "string"}}, []),
        fn("save_page", "Snapshot THIS page for the generator once you have CONCLUDED what "
           "it is — it records the browser page (url + html) AND the captured request(s) "
           "that carried its job data. kind='listing' for a job-listing page: call it for "
           "page 1, then AGAIN each time you confirm the next listing page (page 2, page "
           "3…); 'job_detail' for a single job's page; 'other' otherwise. Pass calls=[index] "
           "with the captured request(s) holding this page's jobs (from triggered_requests / "
           "inspect_request); omit calls if the jobs are in the page itself.",
           {"kind": {"type": "string", "enum": ["listing", "job_detail", "other"]},
            "calls": {"type": "array", "items": {"type": "integer"},
                      "description": "captured request indexes that carried this page's job data"}},
           ["kind"]),
        fn("inspect_request", "Full detail of one captured request by its index "
           "(indexes come from the triggered_requests that goto/click/scroll return).",
           {"index": {"type": "integer"}}, ["index"]),
        fn("abort", "Give up exploration because the site is genuinely INACCESSIBLE to this "
           "browser — an anti-bot/Cloudflare challenge wall you cannot get past, or a page that "
           "never yields real content after real attempts. Use ONLY as a last resort: a reachable "
           "site is NEVER aborted (open a job detail page and finish instead). This ends the run "
           "and reports failure — it does not produce a scraper.",
           {"cause": {"type": "string", "description": "why the site can't be explored, e.g. "
                      "'Cloudflare bot challenge the headless browser cannot pass'"}}, ["cause"]),
        fn("finish", "Declare the discovered flow and end exploration. The listing/detail "
           "pages themselves come from the save_page snapshots you took.",
           {"listing_data_source": {"type": "string", "enum": ["page", "network_call"],
            "description": "WHERE you saw the listing jobs — 'page' if on the live page, "
            "'network_call' if through a captured request."},
            "detail_data_source": {"type": "string", "enum": ["page", "network_call"],
            "description": "WHERE a job's DETAIL data is — 'page' if in the job page, "
            "'network_call' if a per-job request you captured. Omit if you opened no detail pages."},
            "page_size": {"type": "integer", "description": "items per listing page (or the "
                          "item_count of the single full call if there is no pagination)"},
            "total_hint": {"type": "integer", "description": "total jobs on the site if visible"},
            "items_selector": {"type": "string", "description": "ONLY for an HTML/page listing: "
                               "the CSS selector you VERIFIED with query() that matches the real "
                               "job items. Leave empty for a JSON network_call listing — the "
                               "generator reads the JSON field, no selector needed."},
            "plan": {"type": "object", "description":
                     "A step-by-step PLAN telling the code generator exactly how to scrape "
                     "THIS site, grounded STRICTLY in what you actually saw via inspect_request "
                     "(name the REAL keys/params/selectors — do NOT invent field names). "
                     "Free-form ordered steps with your own keys, e.g. {\"step1_paginate\":{...}, "
                     "\"step2_parse_listing\":{...}, \"step3_fetch_details\":{...}}. "
                     "EACH step MUST include a \"note\" string with the concrete instruction/"
                     "caveat the generator needs while coding THAT step. Cover: pagination "
                     "(which param changes & how, page size, when to stop — or state it is a "
                     "SINGLE FULL CALL with no pagination); the listing response FORMAT "
                     "and WHERE the items are (which field; if the body is a ROOT JSON ARRAY "
                     "say 'root array, iterate directly' — do NOT name a wrapper field that is "
                     "not there). Be precise about format: if the body is JSON but a "
                     "field holds an ESCAPED HTML STRING of the cards (json-wrapped-html), the "
                     "note MUST say which field holds the HTML and that it must be parsed with "
                     "the selector (NOT read as a JSON array). Which fields come FROM THE LISTING "
                     "and how; whether a DETAIL page is needed (compare listing vs the detail "
                     "samples). If so, the detail URL MUST be the one that actually RETURNED "
                     "the detail data you saw — give that exact url, or how to FORGE it from "
                     "listing fields (a template) so it matches that same url/pattern. Do NOT "
                     "point at a different listing url/apply field that is not where the detail "
                     "data came from. Name which fields to take from detail (e.g. JSON-LD keys). "
                     "If you are unsure of an exact field/selector, say so in that step's note "
                     "and tell the generator to confirm it against the provided sample."}},
           ["listing_data_source", "plan"]),
    ]
    return tools, handlers


def _approx_tokens(n):
    return max(0, int(n) // 4)  # rough chars->tokens estimate, good enough for a log line


def _call_summary(name, args):
    # show the args that matter IN FULL (urls/selectors), so the log isn't a false signal
    if name == "goto":
        return f"goto {args.get('url', '')}"
    if name == "query":
        idx = f" #{args['index']}" if args.get("index") is not None else ""
        return f"query {args.get('selector')}{idx}"
    if name == "click":
        parts = [f"{k}={args[k]!r}" if k == "text" else f"{k}={args[k]}"
                 for k in ("ref", "index", "text", "selector") if args.get(k) is not None]
        return "click " + " ".join(parts) if parts else "click"
    if name == "inspect_request":
        return f"inspect_request #{args.get('index')}"
    if name == "type":
        return f"type {args.get('selector')} = {args.get('text')!r}"
    if name == "press":
        return f"press {args.get('key')}"
    if name == "scroll":
        return f"scroll x{args.get('times', 3)}"
    if name == "save_page":
        c = f" calls={args['calls']}" if args.get("calls") else ""
        return f"save_page {args.get('kind') or ''}{c}".rstrip()
    if name == "get_links":
        return f"get_links contains={args['contains']!r}" if args.get("contains") else "get_links"
    if not args:
        return name
    return f"{name}(" + ", ".join(f"{k}={str(v)[:120]}" for k, v in args.items()) + ")"


def _result_summary(name, out):
    # one tight line per tool result for the terminal — signal, not full payloads
    if not isinstance(out, dict):
        return str(out)[:120]
    if "error" in out:
        return f"error: {str(out['error'])[:100]}"

    def reqline(o):  # "N reqs, M pending" — always show pending, even 0
        n, p = len(o.get("triggered_requests") or []), o.get("pending_requests") or 0
        return f"{n} reqs, {p} pending"
    if name == "goto":
        full = out.get("html_full_length") or 0
        trimmed = len(out.get("html") or "")
        pct = f" [{100 * (1 - trimmed / full):.0f}% smaller]" if full else ""
        blk = f" | ⛔ {out['blocked']}" if out.get("blocked") else ""
        return (f"{(out.get('url') or '')[:70]} | html ~{_approx_tokens(full)}->"
                f"~{_approx_tokens(trimmed)} tok{pct} | {reqline(out)}{blk}")
    if name == "observe":
        els = out.get("elements") or []
        roles = ", ".join(f"{v} {k}" for k, v in Counter(e.get("role") for e in els).most_common(4))
        mp = out.get("maybe_pagination") or []
        extra = f" | {len(mp)} maybe-pager" if mp else ""
        return f"{len(els)} elements ({roles}) | {len(out.get('headings') or [])} headings{extra}"
    if name == "query":
        src = f" [{out['source']}]" if out.get("source") else ""
        head = f"'{out.get('selector')}' count={out.get('count')}{src}"
        rows = "".join(f"\n        • {((s.get('text') or '').strip()[:100]) or '(no text)'}"
                       for s in (out.get("samples") or []))
        return head + rows
    if name == "inspect_request":
        parts = [out.get("method", ""), str(out.get("status")), out.get("format", "")]
        return f"{' '.join(p for p in parts if p)} | {out.get('url') or ''}"
    if name == "click":
        if out.get("need_choice"):
            return f"{len(out.get('candidates') or [])} candidates — pick index"
        ch = "url changed" if out.get("url_changed") else "no nav"
        return f"{out.get('method')} | {ch} | {reqline(out)}"
    if name == "get_links":
        return f"{out.get('count')} links"
    if name == "save_page":
        return (f"saved {out.get('kind')} calls={out.get('calls')} | "
                f"listing={out.get('listing_snapshots')} detail={out.get('detail_snapshots')}")
    if "triggered_requests" in out:
        return f"ok | {reqline(out)}"
    return ", ".join(f"{k}={str(v)[:40]}" for k, v in out.items())[:140]


def _drop_reason(resp, ct, url):
    # the capture GATE: returns (reason, body). reason None => keep (body is fetched here).
    # Cheap filters run first; the body is fetched only if they pass (image/junk never read).
    # Add future filters here so on_response stays a clean gate->capture.
    if "image/" in ct:  # e.g. image/svg+xml sneaks past KEEP_CT via "xml"
        return "drop-img", None
    if re.search(r"\.(svg|png|jpe?g|gif|webp|ico|woff2?|ttf|eot|css|mp4|webm|avif)$",
                 urlparse(url).path, re.I):  # static assets mis-served as text/html
        return "drop-asset", None
    jsonp = _is_jsonp_api(url)
    if not any(k in ct for k in KEEP_CT) and not jsonp:
        return "drop-ct", None  # real script/asset; JSONP data APIs are rescued by _is_jsonp_api
    if _junk(urlparse(url).hostname):
        return "drop-junk", None
    body = resp.text()
    if jsonp:  # ONLY unwrap when the url is a confirmed JSONP/api endpoint
        body = _unwrap_jsonp(body)
    if len(body) < 120:
        return "drop-small", None
    return None, body


def _elide_context(messages):
    # latest-only: for each big payload group (observe snapshots, goto page-HTML),
    # stub all but the most recent so they don't replay every step (bounds explore cost)
    for tag in (OBSERVE_TAG, PAGE_TAG):
        idx = [i for i, m in enumerate(messages) if isinstance(m, dict)
               and m.get("role") == "tool" and isinstance(m.get("content"), str)
               and m["content"].startswith(tag)]
        for i in idx[:-1]:
            messages[i]["content"] = tag + " [earlier payload elided]"


def explore(url, max_steps=40):
    headless = os.environ.get("HEADLESS", "1") != "0"
    slow_mo = int(os.environ.get("SLOWMO", "0"))
    client = OpenAI()
    captured, nav, snapshots = [], [], {}
    seq = {"n": 0}      # monotonic request-START counter
    req_seq = {}        # request -> seq it was DISPATCHED at; also the live IN-FLIGHT set (a request
    #                     stays in here from start until requestfinished/failed), so len(req_seq) is
    #                     the in-flight count _settle waits on — no separate counter needed.
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, slow_mo=slow_mo)
        ctx = browser.new_context()
        page = ctx.new_page()

        def _req_started(req):
            seq["n"] += 1
            req_seq[req] = seq["n"]  # tag with start order + mark in-flight

        def _req_ended(req):
            req_seq.pop(req, None)   # finished/failed -> no longer in-flight

        page.on("request", _req_started)
        page.on("requestfinished", _req_ended)
        page.on("requestfailed", _req_ended)

        def on_response(resp):
            req = resp.request
            # read the start-seq NOW, before _drop_reason()'s resp.text() blocks on the body —
            # during that wait `requestfinished` fires and _req_ended pops req from req_seq, so a
            # later lookup would read 0 and _since() would drop this (already-captured) call.
            req_start_seq = req_seq.get(req, 0)
            url = req.url
            ct = (resp.headers.get("content-type", "") or "").lower()

            def log(state, idx=""):
                if LOG_NET:
                    print(f"   [net] {req.method:4} {str(resp.status):3} {state:10}{idx} "
                          f"{ct.split(';')[0]:22} {url[:120]}", flush=True)

            try:
                reason, body = _drop_reason(resp, ct, url)
                if reason:
                    return log(reason)
                try:
                    looks_json = "json" in ct or (body or "").lstrip()[:1] in "{["
                    has_array = _find_array(json.loads(body)) if looks_json else False
                except Exception:
                    has_array = False
                captured.append({
                    "url": url, "method": req.method, "seq": req_start_seq,
                    "status": resp.status, "request_headers": dict(req.headers),
                    "post_data": req.post_data, "content_type": ct,
                    "size": len(body), "has_array": has_array,
                    "anchor_count": body.lower().count("<a ") if "html" in ct else 0,
                    "response": body,  # FULL body kept — query(index)/inspect parse it for
                    #                     accurate counts; the model only ever sees bounded excerpts
                })
                log("KEEP", f"#{len(captured) - 1}")
            except Exception:
                log("drop-err")

        page.on("response", on_response)
        tools, handlers = _build_tools_and_handlers(page, ctx, captured, nav, snapshots, req_seq, seq)

        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Base URL: {url}\nDiscover the job listing flow."}]
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2000)
        nav.append(f"goto {url}")

        result_flow = None
        usage = {"prompt": 0, "completion": 0, "total": 0, "calls": 0}
        seen_calls = {}  # break degenerate loops: nudge when the SAME call repeats
        finish_rejects = 0  # consecutive rejected finishes — after a few, force-bail (don't burn steps)
        for step in range(1, max_steps + 1):
            _elide_context(messages)
            resp = client.chat.completions.create(
                model=MODEL, messages=messages, tools=tools, temperature=0)
            u = getattr(resp, "usage", None)
            if u:
                usage["prompt"] += u.prompt_tokens
                usage["completion"] += u.completion_tokens
                usage["total"] += u.total_tokens
                usage["calls"] += 1
            msg = resp.choices[0].message
            messages.append(msg)
            if not msg.tool_calls:
                messages.append({"role": "user", "content": "Use a tool or finish."})
                continue
            done = False
            for tc in msg.tool_calls:
                args = json.loads(tc.function.arguments or "{}")
                reason = args.pop("reason", "")
                name = tc.function.name
                if reason:
                    print(f"\n\U0001f9e0 [explorer {step}/{max_steps}] {reason}")
                print(f"   → {_call_summary(name, args)}")
                if name == "abort":  # last-resort bail: site is inaccessible (bot-wall, etc.)
                    cause = args.get("cause") or "site inaccessible"
                    print(f"   ⤷ aborting: {cause}")
                    result_flow = {"blocked": cause}
                    done = True
                    out = {"ok": True, "aborted": True}
                elif name == "finish":
                    lp = len(snapshots.get("listing", []))
                    dp = len(snapshots.get("job_detail", []))
                    th, ps = args.get("total_hint") or 0, args.get("page_size") or 0
                    if th and ps and th > 2 * ps and lp < 3:  # many pages but <2 transitions seen
                        out = {"ok": False, "error": f"you captured only {lp} listing page(s), "
                               f"but ~{th} jobs at {ps}/page means MANY pages. Advance once "
                               "more and save_page page 3 — you need TWO transitions "
                               "(page 1->2->3) to infer the pagination rule; a single "
                               "transition can be misread. (If advancing yields no NEW items, "
                               "it's the last page — then finishing is fine.)"}
                        finish_rejects += 1
                        print(f"   ⤷ {out['error']}")
                    elif dp < 1:  # title + description are required; description lives on detail
                        out = {"ok": False, "error": "you have NOT opened a job detail page. "
                               "TITLE and DESCRIPTION are required for every job, and the "
                               "description almost always lives ONLY on a job's own page — the "
                               "listing rarely has it. Open a job (goto its url) and "
                               "save_page('job_detail'), then confirm the description is there. "
                               "Do NOT conclude 'the listing is sufficient' unless the listing "
                               "response ITSELF already contains the full description text."}
                        finish_rejects += 1
                        print(f"   ⤷ {out['error']}")
                    else:
                        result_flow = args
                        done = True
                        out = {"ok": True}
                    # repeated rejected finishes WITHOUT intervening progress = the model is stuck
                    # looping (often a bot-wall it can't get past). Nudge toward abort, then force-bail
                    # so we never burn the whole step budget on the same dead end. (finish_rejects is
                    # reset to 0 whenever a save_page snapshot lands below — real progress clears it.)
                    if not done and finish_rejects >= 2:
                        out["error"] += ("\n\n[You have tried to finish repeatedly and cannot meet "
                            "the requirements. If the site is a bot-challenge wall or otherwise "
                            "inaccessible, call abort(cause=...) NOW. Otherwise take the CONCRETE "
                            "missing step (open a real job detail page) before finishing again.]")
                    if not done and finish_rejects >= 3:
                        print("   ⤷ giving up: repeated finish attempts made no progress — bailing")
                        result_flow = {"blocked": "exploration could not complete: repeated finish "
                                       "attempts failed with no new pages (site likely inaccessible "
                                       "/ bot-walled)"}
                        done = True
                        out = {"ok": False, "aborted": True}
                else:
                    try:
                        out = handlers[name](**args)
                    except Exception as e:
                        out = {"error": f"{type(e).__name__}: {e}"}
                    if name == "save_page" and out.get("saved"):
                        finish_rejects = 0  # a new snapshot is real progress — clear the bail counter
                    print(f"   ⤷ {_result_summary(name, out)}")
                if name == "observe":
                    content = OBSERVE_TAG + json.dumps(out, default=str)[:20000]
                elif name == "goto":
                    content = PAGE_TAG + json.dumps(out, default=str)[:20000]
                else:
                    content = json.dumps(out, default=str)[:20000]
                if name != "finish":  # nudge out of degenerate repeat-the-same-call loops
                    sig = f"{name}:{tc.function.arguments}"
                    seen_calls[sig] = seen_calls.get(sig, 0) + 1
                    if seen_calls[sig] >= 3:
                        content += (f"\n\n[STOP: you have made this EXACT call {seen_calls[sig]} "
                                    "times with the same result — repeating won't help. Change "
                                    "approach (different tool/args) or call finish now.]")
                if DUMP and name != "finish":  # echo the exact payload fed to the llm
                    print(f"   ┌── fed to llm ({len(content)} chars) ──────────────")
                    print(content)
                    print("   └────────────────────────────────────────────")
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": content})
            if done:
                break

        cookies = useful_cookies(ctx.cookies(), urlparse(url).hostname)
        final_url = page.url
        browser.close()

    flow = result_flow or {}

    def call_obj(idx):
        e = captured[idx]
        return {"index": idx, "method": e["method"], "url": e["url"],
                "headers": e["request_headers"], "body": e.get("post_data"),
                "status": e["status"], "content_type": e["content_type"],
                "response": _body_view(e["response"], e["content_type"])}

    def from_snapshot(s):  # one save_page snapshot -> a uniform page/sample record
        html = s.get("page_html")
        return {"page_url": s.get("page_url"), "page_html": html,
                "json_ld": _ld_from_html(html),
                "network_calls": [call_obj(i) for i in (s.get("calls") or [])]}

    # the model DECLARES where the listing jobs live; pages/samples come from the ordered
    # save_page snapshots it took (listing 1/2/3..., each a full page+network bundle).
    listing_ds = flow.get("listing_data_source") or "page"
    detail_ds = flow.get("detail_data_source") or "page"
    pages = [from_snapshot(s) for s in snapshots.get("listing", [])]
    samples = [from_snapshot(s) for s in snapshots.get("job_detail", [])]
    for rec in pages[1:] + samples[1:]:  # html is for the generator — first page/sample is enough
        rec["page_html"] = None

    return {
        "seed_url": url,
        "final_url": final_url,
        "blocked": flow.get("blocked"),  # set when the explorer aborted (bot-wall / inaccessible)
        "plan": flow.get("plan") or {"note": "max_steps reached without finish"},
        "listing": {
            "data_source": listing_ds,
            "page_size": flow.get("page_size"),
            "total_hint": flow.get("total_hint"),
            "items_selector": flow.get("items_selector"),
            "pages": pages,
        },
        "detail": {"data_source": detail_ds, "samples": samples},
        "cookies": cookies,
        "nav_path": nav,
        "usage": usage,
    }
