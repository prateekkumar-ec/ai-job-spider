"""Browser tool layer for the explorer agent.

Everything the recon agent can DO in the page: the tool schemas + handlers (goto/click/observe/
query/save_page/inspect_request/…) and consent & overlay dismissal. Response parsing lives in
netutils (imported below). The dependency runs explorer.py -> explorer_tools -> netutils, one-way.
"""
import re
import time
from job_scraper import config
from job_scraper.generate.netutils import body_view, lean_html, query_html, blocked_reason, zoom_html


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



def build_tools_and_handlers(page, ctx, captured, nav, snapshots, req_seq, seq):
    def entry_view(e, i):
        v = {"index": i, "method": e["method"], "url": e["url"][:120],
             "ct": e["content_type"].split(";")[0], "status": e["status"],
             "size": e["size"], "array": e["has_array"],
             "anchors": e["anchor_count"], "has_body": bool(e["post_data"])}
        if e.get("hint"):  # e.g. a kept JS chunk flagged at the gate with its job-array count
            v["hint"] = e["hint"]
        return v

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
               "html": lean_html(content, max_chars=16000),
               "html_full_length": len(content),
               **_reqs(start)}
        blocked = blocked_reason(title, content)
        if blocked:
            res["blocked"] = blocked
            res["blocked_note"] = (
                "This page looks like an anti-bot challenge wall. If it shows no real site content, "
                "the browser can't get past it: try at most one other URL or host, then "
                "abort(cause=...). If it does show real content, it is not a wall; continue.")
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

    # Besides the window, scroll every SIZABLE scrollable element to its bottom. Many listings
    # (PeopleSoft Fluid grids, infinite-scroll widgets) put the rows in their own overflow:auto
    # container, so a plain window scroll never reaches the bottom of THAT element and its lazy-load
    # postback never fires. We scroll every scrollable element rather than guess which holds the jobs
    # — but SKIP tiny ones (clientHeight < 200px: filter/facet option lists, small dropdowns) so we
    # don't churn unrelated widgets. The window scroll below is unchanged (no regression).
    _SCROLL_ALL = """() => {
        let n = 0;
        for (const el of document.querySelectorAll('*')) {
            const s = getComputedStyle(el);
            if (/(auto|scroll)/.test(s.overflowY)
                    && el.scrollHeight > el.clientHeight + 50
                    && el.clientHeight >= 200) {   // skip tiny filter-option scrollers
                el.scrollTop = el.scrollHeight; n++;
            }
        }
        return n;
    }"""

    def scroll(times=3):
        start = seq["n"]
        for _ in range(min(times, 6)):
            page.mouse.wheel(0, 12000)          # window scroll (unchanged)
            try:
                page.evaluate(_SCROLL_ALL)      # in-container lazy lists (grid/list with own scroll)
            except Exception:
                pass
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
        out.update(body_view(e["response"], e["content_type"]))
        return out

    def find_in_responses(texts):
        # given a few SHORT (2-3 word) fragments taken from a job you can SEE on the page, find which
        # captured responses actually contain them, ranked by how many fragments each holds — so the
        # call carrying the FULL job data (matches all of them) outranks the page/teaser (matches only
        # the title). searches ALL captures: data is usually loaded at goto, not the latest click, so
        # scoping to the last action would miss it. short fragments beat a whole sentence — captured
        # bodies often have markup between words, so a long phrase wouldn't match even when it's there.
        needles = [t.strip() for t in (texts or []) if t and t.strip()]
        if not needles:
            return {"error": "pass an array of 2-3 word strings (from a visible job) to search for"}
        if not captured:
            return {"error": "nothing captured yet — run goto first"}
        matches = []
        for i, e in enumerate(captured):
            low = (e.get("response") or "").lower()
            hits = [t for t in needles if t.lower() in low]
            if hits:
                matches.append({"index": i, "url": e["url"][:120],
                                "ct": e["content_type"].split(";")[0],
                                "matched": len(hits), "of": len(needles)})
        matches.sort(key=lambda m: m["matched"], reverse=True)
        out = {"searched": len(captured), "fragments": len(needles), "matches": matches}
        if not matches:
            out["note"] = ("no captured response contains these — the jobs are likely ONLY in the "
                           "page HTML (no data call). Use the page as the listing source.")
        else:
            out["note"] = ("inspect_request the TOP match (highest matched/of) — that call holds the "
                           "real data. A call matching MORE fragments than the page has fuller data "
                           "(e.g. full description vs the listing teaser); prefer it as the source.")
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
      // Group by role + PARENT container. A run of >5 identical siblings (job links, 100+ facets) is
      // collapsed so it can't starve the budget — but instead of a blind "first 5 + N more" (which
      // silently BURIES a pager/odd link sitting among the group, e.g. "View Next 50 >>" among 50 job
      // links), we emit: first 5 + up to 5 ODDS (the group members whose href/text SHAPE is a minority
      // vs the dominant pattern) + the "+N more" marker + last 5. ~+10 elements per big group, and the
      // anomalies (pagers, "Back to Search", "Load More") surface generically — no pager-specific rule.
      const sig = e => (e.getAttribute('role')||e.tagName.toLowerCase()) + '|'
        + (e.parentElement ? e.parentElement.tagName + '.' + (e.parentElement.className||'') : '');
      // SHAPE signature within a group: normalized href (digits->#, param KEYS only, no values), or
      // if no href, a text shape (length bucket + has-digit + first word). The minority shape = odd.
      const shape = e => {
        const h = e.getAttribute && e.getAttribute('href');
        if (h) {
          try { const u = new URL(h, location.href);
            const keys = [...u.searchParams.keys()].sort().join(',');
            return 'h:' + u.pathname.replace(/\d+/g,'#') + '?' + keys;
          } catch(_) { return 'h:' + h.replace(/\d+/g,'#'); }
        }
        const t = (e.innerText||e.value||'').trim();
        return 't:' + Math.min(6, Math.round(t.length/12)) + (/\d/.test(t)?'d':'') + '|' + (t.split(/\s+/)[0]||'').toLowerCase();
      };
      const raw = Array.from(document.querySelectorAll(
        'a[href],button,[role=button],[role=link],input,select,textarea')).filter(vis);
      const groups = {};                                // sig -> ordered members
      raw.forEach(e => { const s=sig(e); (groups[s]=groups[s]||[]).push(e); });
      const KEEP=5, ODD=5, TAIL=5, CAP=160, elements=[]; let ref=0;
      const mk = e => { if (e.getAttribute('data-ok-ref')!==null) return null;  // dedupe
        e.setAttribute('data-ok-ref', ref);
        const o = {ref, role:(e.getAttribute('role')||e.tagName.toLowerCase()),
          name:(e.innerText||e.getAttribute('aria-label')||e.value||
                e.getAttribute('placeholder')||'').trim().slice(0,80),
          href:e.getAttribute('href')}; ref++; return o; };
      const push = e => { const o = mk(e); if (o) elements.push(o); };
      for (const e of raw) {                            // walk in DOM order; expand each group once at its first member
        const s = sig(e);
        const g = groups[s];
        if (!g) continue;                               // already expanded
        delete groups[s];
        if (g.length <= KEEP) { g.forEach(push); }      // small group: keep all
        else {
          // dominant shape = most common; odds = members whose shape is in the minority
          const sc = {}; g.forEach(x => { const k=shape(x); sc[k]=(sc[k]||0)+1; });
          const dom = Object.keys(sc).sort((a,b)=>sc[b]-sc[a])[0];
          const odds = g.filter(x => shape(x) !== dom).slice(0, ODD);
          g.slice(0, KEEP).forEach(push);               // first 5
          odds.forEach(push);                           // odd ones out (pagers etc.)
          elements.push({role:(g[0].getAttribute('role')||g[0].tagName.toLowerCase()),
                         collapsed:'+'+(g.length-KEEP)+' more similar'});
          g.slice(-TAIL).forEach(push);                 // last 5 (pagers often sit at the end)
        }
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
      const outer = els.length === 1 ? els[0].outerHTML.slice(0, 500000) : null;
      return {selector:q.selector, count:els.length, samples, outer};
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
            out = query_html(body, e["content_type"], selector, limit, index)
            # 0 matches in this raw HTML while data-bearing JSON calls WERE captured: the real data
            # may be coming from those captured APIs rather than the page source. Nudge (not force)
            # the model to treat them as evidence — a generic tool hint, no assumptions about what's
            # being searched. Only when such calls exist; else a 0 is just a wrong selector.
            if out.get("count") == 0:
                api_idx = [i for i, c in enumerate(captured)
                           if "json" in (c.get("content_type") or "") and (c.get("response") or "")]
                if api_idx:
                    out["hint"] = (f"0 matches in this raw HTML. The real data may be coming from "
                                   f"captured APIs ({api_idx[:5]}) — you can use them as evidence. "
                                   "Use inspect_request / find_in_responses to check those responses "
                                   "and, if the data is there, treat it as data_source=network_call.")
            return out
        try:
            r = page.evaluate(query_js, {"selector": selector, "limit": limit})
            outer = r.pop("outer", None) if isinstance(r, dict) else None
            if outer:  # single match: show what is inside it
                r["inner"] = zoom_html(outer)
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
                "inspect_request": inspect_request, "observe": observe, "query": query,
                "find_in_responses": find_in_responses}

    def fn(name, desc, props, req):
        if config.SHOW_REASONING:  # dev-only narration arg (gated like the generator; off = zero cost)
            props = {**props, "reason": {"type": "string",
                     "description": "First-person narration of what you observe now and "
                     "what you are about to do, e.g. 'Looks like the home page, looking "
                     "for a careers link'."}}
            req = req + ["reason"]
        return {"type": "function", "name": name, "description": desc,
                "parameters": {"type": "object", "properties": props, "required": req}}

    tools = [
        fn("goto", "Navigate to a real page and get it back as trimmed HTML (scripts/styles/media "
           "removed, structural attributes kept, repeated siblings collapsed) to learn its "
           "structure and class names. This is the RENDERED page, after its JavaScript ran; the "
           "browserless scraper gets only the raw server HTML, which can differ, so check "
           "selectors against it with query(selector, index=N). Never goto an API/data URL: its "
           "response is already captured; read it with inspect_request. Cookie/consent banners "
           "are dismissed automatically. A suspected bot-challenge wall is flagged as \"blocked\".",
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
        fn("query", "Run a CSS selector and get the match COUNT plus a few sample elements "
           "(text/href/html). By default it runs on the live page, which is RENDERED (after "
           "JavaScript) and can include elements the browserless scraper never receives; pass "
           "index=N to run it on a CAPTURED response's raw HTML instead, which is what the "
           "scraper gets. Use class names and hrefs you saw in the goto HTML. Use it to find and "
           "COUNT the real job items and to tell featured/recommended widgets apart from the "
           "regular list. A single match also returns `inner`: that element's trimmed HTML with "
           "every child kept, to look inside a container.",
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
           "with the captured request(s) holding this page's jobs (not an unrelated side "
           "request) (from triggered_requests / inspect_request); omit calls if the jobs are in "
           "the page itself.",
           {"kind": {"type": "string", "enum": ["listing", "job_detail", "other"]},
            "calls": {"type": "array", "items": {"type": "integer"},
                      "description": "captured request indexes that carried this page's job data"}},
           ["kind"]),
        fn("inspect_request", "Full detail of one captured request by its index (indexes come "
           "from the triggered_requests that goto/click/scroll return): the request (method, url, "
           "headers, body) and its response as `format` plus `items_excerpt`, a trimmed view in "
           "which arrays show their first items and \"(+N more)\".",
           {"index": {"type": "integer"}}, ["index"]),
        fn("find_in_responses", "Find which captured responses actually contain data you can see on "
           "the page — use it whenever you need to locate which request holds the listing/job/detail "
           "data (instead of guessing from url/size). Pass `texts`: an "
           "array of SHORT 2-3 word fragments copied from what you see (e.g. a few title words, a "
           "few description words, a location). Returns each matching request ranked by how many "
           "fragments it contains; the one matching the MOST is where the fullest data lives — "
           "inspect_request it. Use 2-3 word fragments, NOT a whole sentence (captured bodies often "
           "have markup between words, so a long phrase won't match).",
           {"texts": {"type": "array", "items": {"type": "string"},
                      "description": "2-3 word fragments copied from data visible on the page"}},
           ["texts"]),
        fn("abort", "Give up exploration because the site is genuinely INACCESSIBLE to this "
           "browser — an anti-bot/Cloudflare challenge wall you cannot get past, or a page that "
           "never yields real content after real attempts. Use ONLY as a last resort: a reachable "
           "site is NEVER aborted — finish it instead (open a detail page if there is one, or "
           "finish with per_job_detail_page=false if descriptions are embedded in the listing). "
           "Having no per-job detail page is NOT a reason to abort. This ends the run "
           "and reports failure — it does not produce a scraper.",
           {"cause": {"type": "string", "description": "why the site can't be explored, e.g. "
                      "'Cloudflare bot challenge the headless browser cannot pass'"}}, ["cause"]),
        fn("finish", "Declare the discovered flow and end exploration. The listing/detail "
           "pages themselves come from the save_page snapshots you took.",
           {"listing_data_source": {"type": "string", "enum": ["page", "network_call"],
            "description": "Where the listing jobs come from: 'page' if the page's raw server "
            "HTML holds them, 'network_call' if a captured request does."},
            "per_job_detail_page": {"type": "boolean", "description": "Does each job have its own "
            "detail page? true = yes (you opened one and saved a job_detail snapshot). false = no: "
            "the listing itself holds every job's full description. Say false only after "
            "confirming that, never to skip finding a real detail page."},
            "detail_data_source": {"type": "string", "enum": ["page", "network_call"],
            "description": "Where a job's detail data comes from: 'page' if the job page's raw "
            "server HTML holds it, 'network_call' if a per-job request you captured does. Omit if "
            "per_job_detail_page is false."},
            "page_size": {"type": "integer", "description": "items per listing page (or the "
                          "number of items in the single full call if there is no pagination)"},
            "total_hint": {"type": "integer", "description": "total jobs on the site if visible"},
            "no_openings": {"type": "object", "description":
                            "Only when the careers page explicitly states it has no open roles "
                            "right now (e.g. 'No open positions', 'None right now'): the "
                            "statement and the element that shows it, both checked against the "
                            "saved listing page. Omit it otherwise.",
                            "properties": {
                                "text": {"type": "string", "description": "the statement, copied "
                                         "exactly from the page"},
                                "selector": {"type": "string", "description": "CSS selector of "
                                             "the element that shows the statement, verified "
                                             "with query(selector, index=N)"}},
                            "required": ["text", "selector"]},
            "items_selector": {"type": "string", "description": "CSS selector matching the real "
                               "job items when they are HTML (the page, or an HTML response or "
                               "field), verified on the raw HTML with query(selector, index=N). "
                               "Leave empty for a JSON listing: the generator reads the JSON "
                               "field instead."},
            "plan": {"type": "object", "description":
                     "The plan the generator codes from, using only the real keys, params and "
                     "selectors you saw. Ordered steps with your own keys (e.g. "
                     "{\"step1_paginate\": {...}, \"step2_parse_listing\": {...}, "
                     "\"step3_fetch_details\": {...}}); each step has a \"note\" with the concrete "
                     "instruction for coding it. Cover:\n"
                     "- pagination: which param changes and by how much, the page size, and when "
                     "it stops; or that it is a single full call\n"
                     "- the listing format and where the items are: a JSON field, a root array "
                     "(\"iterate directly\"), or a JSON field holding an HTML string (name the "
                     "field; parse it with the selector, not as a JSON array)\n"
                     "- which fields come from the listing, and whether a detail page is needed\n"
                     "- if so, the detail URL that actually returned the detail data (exact, or a "
                     "template from listing fields; never an apply link) and which fields to take "
                     "from it, naming every part of the description\n"
                     "If you are unsure of a field or selector, say so in that step's note and "
                     "tell the generator to confirm it against the sample."}},
           ["listing_data_source", "per_job_detail_page", "plan"]),
    ]
    return tools, handlers
