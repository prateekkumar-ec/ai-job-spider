import os
import re
import sys
import json
import contextlib
from collections import Counter
from urllib.parse import urlparse
from openai import OpenAI
from playwright.sync_api import sync_playwright
from pyvirtualdisplay import Display   # virtual X display so a HEADED browser runs on a screenless server (Xvfb)
from job_scraper import config
from job_scraper.usage import accumulate_token_details
from job_scraper.generate.netutils import (KEEP_CT, junk, find_array, useful_cookies,
                      is_jsonp_api, unwrap_jsonp, base_domain, body_view, job_data_array,
                      count_job_arrays, ld_from_html)
from job_scraper.generate.explorer_tools import build_tools_and_handlers

# Some sites (Next.js/React) bake their job listings into a first-party JS chunk instead of a JSON
# API, so the normal content-type gate would drop them. We rescue ONLY first-party, non-JSONP JS
# that is modest in size AND whose embedded array looks like job data (see netutils.job_data_array).
JS_DATA_MAX = 1_500_000       # bytes; bigger first-party JS is almost certainly a code bundle

MODEL = config.EXPLORER_MODEL
LOG_NET = config.LOG_NET
DUMP = config.DUMP  # echo the FULL content fed to the llm per tool call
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
abort(cause=...). Do NOT loop on goto or finish against a wall: retrying finish on an
inaccessible site only burns steps. abort is ONLY for a genuinely inaccessible site (a
bot-wall / unreachable host) — a reachable site is ALWAYS finished, never aborted. A site
whose jobs have no separate detail page (descriptions embedded in the listing — common for
small single-page career pages with only a few jobs) is NOT inaccessible: finish it with
per_job_detail_page=false. Never abort just because there is no per-job detail page.

Your eyes and hands on the page:
- goto(url): navigate AND get the page back as TRIMMED HTML — its real structure with
  the actual class names, repeated siblings collapsed, noise removed. READ it to learn
  the real selectors instead of guessing. Note this is the BROWSER-RENDERED DOM (the page
  AFTER its JavaScript has run); the scraper is browserless and only ever sees the RAW server
  HTML, which can differ. A selector here counts for data_source=page ONLY if it also exists
  in that raw HTML; if it does not, the page may be client-rendered and its jobs come from a
  captured request rather than the page — so do NOT finish with data_source=page.
- observe(): the current page's structure — url, title, headings, and every
  interactive element with a stable `ref`. To click reliably, use click(ref=N) with a
  ref observe() gave you.
- query(selector): run a CSS selector against the LIVE (rendered) DOM and get the match
  COUNT plus a few sample elements. Use the real classes/hrefs you SAW in the goto HTML; do
  not guess names. READ the samples — a match is NOT proof; confirm they hold real job
  TITLES/data. A live-DOM count reflects the RENDERED page, so it can include elements the
  browserless scraper never receives; pass index=N to run the SAME selector against a
  CAPTURED response's RAW HTML — that raw match is what a data_source=page selector must have.
- save_page(kind, calls=[index]): SNAPSHOT this page for the generator once you've
  concluded what it is — records the page (url+html) and the captured call(s) carrying its
  jobs. kind='listing' (snapshot page 1, then each next page you confirm) or 'job_detail'.
  calls = the call that actually RETURNS THE JOB ARRAY, not an unrelated side request;
  omit when the jobs are in the page itself.
- goto/click/scroll return "triggered_requests"; inspect_request(index) shows a
  captured request's full response shape and item_count.

Never goto an API/data request in the browser — you already have its response captured;
read it with inspect_request and query(selector, index=N). Only goto real pages, and move
through the site via its links and buttons. If the page is NOT the real source — an empty shell (e.g. a listing inside an
iframe, where the live DOM shows nothing) OR a client-rendered page (the jobs show in the
rendered DOM but are absent from the raw page HTML) — the jobs come from a captured request;
inspect_request the captured requests to find the one that holds them.

Cookie/consent banners are dismissed automatically after every goto.

Work through it:
1. goto the seed URL and read the returned HTML: home or already a listing? If home,
   goto the careers/jobs path.
2. Find where the jobs REALLY are: read the goto HTML / query() for real job TITLES, AND
   inspect_request the captured calls for a response that holds them. To pinpoint which call
   without guessing, use find_in_responses with a few 2-3 word fragments from one visible job
   (title + a couple description/location words) — the response matching the MOST fragments is
   where the fullest data lives (a call that beats the page likely has the full description vs a
   listing teaser). Decide data_source from whichever truly carries the jobs (you must SEE real
   titles, not just a class/field match). The scraper has no browser, so if it's a call it must
   be one you can page by changing params/payload. Then save_page('listing', calls=[index]) —
   calls = the call that returns the job array (omit if jobs are in the page itself).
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
   unless the listing response ITSELF contains the full description — but if it DOES (a small
   single-page site can embed each full description right in the listing), that is a valid
   site: finish with per_job_detail_page=false and no job_detail snapshot. A site with only
   1-2 jobs and no separate per-job page is normal, NOT a failure.

Then call finish: report the `items_selector` you VERIFIED with query() and the `plan`
(see its description for what it must cover). Do not finish until you have confirmed,
by counting and comparing pages, how many jobs there are and how to page through them."""

if config.SHOW_REASONING:  # dev-only narration (gated like the generator); off = zero cost in prod
    SYSTEM += ('\n\nNARRATION: on EVERY tool call also set "reason" to a short first-person sentence '
               "— what you just observed and what you are about to do.")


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


def _drop_reason(resp, ct, url, page_host=None):
    # the capture GATE: returns (reason, body). reason None => keep (body is fetched here).
    # Cheap filters run first; the body is fetched only if they pass (image/junk never read).
    # Add future filters here so on_response stays a clean gate->capture.
    p = urlparse(url)
    if "image/" in ct:  # e.g. image/svg+xml sneaks past KEEP_CT via "xml"
        return "drop-img", None
    if re.search(r"\.(svg|png|jpe?g|gif|webp|ico|woff2?|ttf|eot|css|mp4|webm|avif)$",
                 p.path, re.I):  # static assets mis-served as text/html
        return "drop-asset", None
    if ("javascript" in ct or re.search(r"\.m?js$", p.path, re.I)) and not is_jsonp_api(url):
        # JS is normally a code bundle (drop). Rescue ONLY a first-party, modest-size chunk whose
        # EMBEDDED ARRAY looks like job data — some sites bake the listing into a JS chunk, not a
        # JSON API. (JSONP is excluded here so it falls through to the unwrap path below.)
        if not page_host or base_domain(p.hostname) != base_domain(page_host):
            return "drop-js-3p", None       # third-party / CDN bundle — never our data
        body = resp.text()
        if len(body) > JS_DATA_MAX:
            return "drop-js-big", None       # too large to be a data chunk; a real bundle
        if not job_data_array(body):
            return "drop-js-code", None      # framework/code chunk — array isn't job data
        return None, body                    # data-bearing JS — keep it
    jsonp = is_jsonp_api(url)
    if not any(k in ct for k in KEEP_CT) and not jsonp:
        return "drop-ct", None  # real script/asset; JSONP data APIs are rescued by is_jsonp_api
    if junk(urlparse(url).hostname):
        return "drop-junk", None
    body = resp.text()
    if jsonp:  # ONLY unwrap when the url is a confirmed JSONP/api endpoint
        body = unwrap_jsonp(body)
    if len(body) < 120:
        return "drop-small", None
    return None, body


def _elide_context(messages):
    # latest-only: for each big payload group (observe snapshots, goto page-HTML),
    # stub all but the most recent so they don't replay every step (bounds explore cost).
    # payloads ride in function_call_output items (Responses API tool results).
    for tag in (OBSERVE_TAG, PAGE_TAG):
        idx = [i for i, m in enumerate(messages) if isinstance(m, dict)
               and m.get("type") == "function_call_output" and isinstance(m.get("output"), str)
               and m["output"].startswith(tag)]
        for i in idx[:-1]:
            messages[i]["output"] = tag + " [earlier payload elided]"


def _display_ctx(headless):
    """A HEADED browser gets the explorer past client-rendered/anti-bot sites a headless browser
    mis-reads (verified on Notion: headless keeps mis-choosing data_source=page, while headed
    reliably picks the captured API). A server has no X screen, so start a virtual one (Xvfb) when
    we're headed and no real DISPLAY exists. No-op when headless, or when a real DISPLAY is already
    present (local dev). Set HEADLESS=0 to run headed. Needs the `xvfb` system package."""
    # Xvfb is a Linux-only virtual X server. On macOS/Windows a headed browser uses the native
    # window server directly (no Xvfb), and if a real X DISPLAY already exists we use that. So only
    # spin up a virtual display when we're headed, on Linux, with no display available.
    if headless or not sys.platform.startswith("linux") or os.environ.get("DISPLAY"):
        return contextlib.nullcontext()
    return Display(size=(1366, 768))


def explore(url, max_steps=40):
    headless = config.HEADLESS
    slow_mo = config.SLOWMO
    client = OpenAI(api_key=config.OPENAI_API_KEY)
    page_host = urlparse(url).hostname   # first-party check for the JS-data rescue in _drop_reason
    captured, nav, snapshots = [], [], {}
    seq = {"n": 0}      # monotonic request-START counter
    req_seq = {}        # request -> seq it was DISPATCHED at; also the live IN-FLIGHT set (a request
    #                     stays in here from start until requestfinished/failed), so len(req_seq) is
    #                     the in-flight count _settle waits on — no separate counter needed.
    with _display_ctx(headless), sync_playwright() as p:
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
                reason, body = _drop_reason(resp, ct, url, page_host)
                if reason:
                    return log(reason)
                try:
                    looks_json = "json" in ct or (body or "").lstrip()[:1] in "{["
                    has_array = find_array(json.loads(body)) if looks_json else False
                except Exception:
                    has_array = False
                hint = None
                if not has_array and "javascript" in ct:  # kept JS passed the data-array gate
                    has_array = True
                    n = count_job_arrays(body)            # how many job-like arrays it embeds
                    if n:
                        hint = (f"{n} suspected job-data array(s) embedded in this JS chunk — most JS "
                                "is dropped as code, so this is a likely data source, not junk")
                captured.append({
                    "url": url, "method": req.method, "seq": req_start_seq,
                    "status": resp.status, "request_headers": dict(req.headers),
                    "post_data": req.post_data, "content_type": ct, "hint": hint,
                    "size": len(body), "has_array": has_array,
                    "anchor_count": body.lower().count("<a ") if "html" in ct else 0,
                    "response": body,  # FULL body kept — query(index)/inspect parse it for
                    #                     accurate counts; the model only ever sees bounded excerpts
                })
                log("KEEP", f"#{len(captured) - 1}")
            except Exception:
                log("drop-err")

        page.on("response", on_response)
        tools, handlers = build_tools_and_handlers(page, ctx, captured, nav, snapshots, req_seq, seq)

        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Base URL: {url}\nDiscover the job listing flow."}]
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2000)
        nav.append(f"goto {url}")

        result_flow = None
        # everything needed to price this run later: model + the three rate buckets. `input`
        # already includes `cached` (split out because cached bills cheaper); `output` already
        # includes reasoning tokens (billed at the output rate) — so no separate field for it.
        usage = {"model": MODEL, "input": 0, "cached": 0, "output": 0, "calls": 0}
        seen_calls = {}  # break degenerate loops: nudge when the SAME call repeats
        finish_rejects = 0  # consecutive rejected finishes — after a few, force-bail (don't burn steps)
        for step in range(1, max_steps + 1):
            _elide_context(messages)
            resp = client.responses.create(
                model=MODEL, input=messages, tools=tools,
                parallel_tool_calls=False,
                reasoning={"effort": config.REASONING_EFFORT})
            u = getattr(resp, "usage", None)
            if u:
                usage["input"] += u.input_tokens
                usage["output"] += u.output_tokens
                usage["calls"] += 1
                accumulate_token_details(usage, u)
            calls = [it for it in resp.output if getattr(it, "type", None) == "function_call"]
            if not calls:
                messages.append({"role": "user", "content": "Use a tool or finish."})
                continue
            done = False
            for tc in calls:
                # function_call must precede its function_call_output in the input list
                messages.append({"type": "function_call", "call_id": tc.call_id,
                                 "name": tc.name, "arguments": tc.arguments})
                args = json.loads(tc.arguments or "{}")
                reason = args.pop("reason", "")
                name = tc.name
                if reason:  # reasoning on (dev): step counter + the narration
                    print(f"\n\U0001f9e0 [explorer {step}/{max_steps}] {reason}")
                else:       # reasoning off (prod): keep the step counter for monitoring
                    print(f"\n[explorer {step}/{max_steps}]")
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
                    elif args.get("per_job_detail_page") and dp < 1:
                        # the model says each job has its own detail page but never saved one —
                        # TITLE and DESCRIPTION are required and the description lives on that page.
                        out = {"ok": False, "error": "you set per_job_detail_page=true but have NOT "
                               "opened a job detail page. TITLE and DESCRIPTION are required for "
                               "every job, and the description almost always lives ONLY on a job's "
                               "own page. Open a job (goto its url) and save_page('job_detail'), "
                               "then confirm the description is there. If instead the listing "
                               "response ITSELF already contains the full description text for "
                               "every job, set per_job_detail_page=false and finish."}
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
                    sig = f"{name}:{tc.arguments}"
                    seen_calls[sig] = seen_calls.get(sig, 0) + 1
                    if seen_calls[sig] >= 3:
                        content += (f"\n\n[STOP: you have made this EXACT call {seen_calls[sig]} "
                                    "times with the same result — repeating won't help. Change "
                                    "approach (different tool/args) or call finish now.]")
                if DUMP and name != "finish":  # echo the exact payload fed to the llm
                    print(f"   ┌── fed to llm ({len(content)} chars) ──────────────")
                    print(content)
                    print("   └────────────────────────────────────────────")
                messages.append({"type": "function_call_output", "call_id": tc.call_id,
                                 "output": content})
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
                "response": body_view(e["response"], e["content_type"])}

    def from_snapshot(s):  # one save_page snapshot -> a uniform page/sample record
        html = s.get("page_html")
        return {"page_url": s.get("page_url"), "page_html": html,
                "json_ld": ld_from_html(html),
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
