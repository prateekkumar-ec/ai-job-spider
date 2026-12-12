import re
import json
from urllib.parse import urlparse
from bs4 import BeautifulSoup, Comment
from openai import OpenAI
from job_scraper import config
from job_scraper.usage import accumulate_token_details
from job_scraper.runner import run_scraper
from job_scraper.normalize import normalize
from job_scraper.generate.prompts import GENERATOR_SYSTEM
from job_scraper.no_openings import CHANGED_MESSAGE

MODEL = config.GENERATOR_MODEL

CANONICAL = [
    "job_title", "job_id", "location",
    "job_description", "job_url",
]

SYSTEM = GENERATOR_SYSTEM.replace("{fields}", ", ".join(CANONICAL))


def _allow_hosts(rc):
    hosts = {urlparse(rc.get("seed_url") or "").hostname,
             urlparse(rc.get("final_url") or "").hostname}

    def add(u):
        if u:
            hosts.add(urlparse(u).hostname)

    for cap in (rc.get("listing") or {}).get("pages", []):
        add(cap.get("page_url"))
        for nc in cap.get("network_calls", []):
            add(nc.get("url"))
    for cap in (rc.get("detail") or {}).get("samples", []):
        add(cap.get("page_url"))
        for nc in cap.get("network_calls", []):
            add(nc.get("url"))
    for step in (rc.get("nav_path") or []):  # every page the explorer actually visited
        for u in re.findall(r"https?://[^\s]+", str(step)):
            add(u)
    return sorted(h for h in hosts if h)


TOOLS = [
    {
        "type": "function",
        "name": "run_candidate",
        "description": "Run candidate scraper code live in the sandbox and return rows/errors.",
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
        },
    },
    {
        "type": "function",
        "name": "finalize",
        "description": "Store the final, tested scraper code as the artifact.",
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string"}, "notes": {"type": "string"}},
            "required": ["code"],
        },
    },
]

if config.SHOW_REASONING:  # dev-only narration (like the explorer's `reason` arg): a cheap per-call
    # sentence, printed each turn. Added to the schema + prompt ONLY when enabled, so prod pays zero.
    for _t in TOOLS:
        _t["parameters"]["properties"]["reason"] = {
            "type": "string",
            "description": "one short first-person sentence: what you just saw and what you're doing now",
        }
    SYSTEM += ('\n\nNARRATION: on EVERY run_candidate/finalize call, also set "reason" to one short '
               "first-person sentence — what you just observed and what you are about to do.")


def _lean_html(html, max_chars=24000):
    # trim recon page_html before feeding it to the model: drop scripts/styles/media AND page
    # chrome (header/footer/nav/aside + search/alert FORMS and their controls), strip non-
    # structural attributes, collapse repeated siblings (keep 3) — so the job-card structure and
    # the DESCRIPTION are VISIBLE within budget instead of buried past a raw truncation. The
    # generated scraper is browserless (no clicking; pagination is param/body-driven), so nav/
    # buttons/forms are pure noise — dropping them is what lets e.g. a SuccessFactors page's
    # description (~50k chars deep behind filter/alert forms) actually reach the model.
    try:
        soup = BeautifulSoup(html or "", "lxml")
    except Exception:
        return (html or "")[:max_chars]
    for t in soup(["script", "style", "svg", "noscript", "iframe", "link", "meta", "head",
                   "img", "picture", "source", "canvas", "video", "audio", "template",
                   "br", "hr", "path",
                   "header", "footer", "nav", "aside", "form", "button", "input",
                   "select", "textarea", "label", "option", "fieldset"]):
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


def _trim_call(nc, val_cap=200, total_cap=8000):
    # trim a captured network_call before it goes to the generator. A WebForms/CSRF POST body
    # carries huge opaque tokens (__VIEWSTATE, __EVENTVALIDATION, base64 — hundreds of KB) that
    # are session-bound and CAN'T be replayed statically anyway. Truncate each long value but
    # KEEP every param name, so the model sees the body's SHAPE and knows which tokens to harvest
    # live. (response is already trimmed upstream; this just kills the body bloat.)
    nc = dict(nc)
    for key in ("body", "post_data"):
        b = nc.get(key)
        if not isinstance(b, str) or len(b) <= total_cap:
            continue
        if "=" in b and "&" in b:  # form-urlencoded: keep the keys, truncate the values
            parts = []
            for kv in b.split("&"):
                k, sep, v = kv.partition("=")
                if len(v) > val_cap:
                    v = v[:val_cap] + "...(+%d more chars)" % (len(v) - val_cap)
                parts.append(k + sep + v)
            nc[key] = "&".join(parts)
        else:
            nc[key] = b[:total_cap] + "...(+%d more chars)" % (len(b) - total_cap)
    return nc


def _page_view(cap, ds):
    # Feed only what the stage's data_source needs: the network response OR the html.
    v = {"page_url": cap.get("page_url")}
    if ds == "network_call":
        v["network_calls"] = [_trim_call(c) for c in (cap.get("network_calls") or [])]
    else:
        v["page_html"] = _lean_html(cap.get("page_html") or "", max_chars=24000)
        v["json_ld"] = cap.get("json_ld")
    return v


def _detail_view(cap, ds):
    v = {"page_url": cap.get("page_url")}
    if ds == "network_call":
        v["network_calls"] = [_trim_call(c) for c in (cap.get("network_calls") or [])]
    else:
        v["json_ld"] = cap.get("json_ld")
        v["page_html"] = _lean_html(cap.get("page_html") or "", max_chars=24000)
    return v


def _trim_sample(rows, n=2, cap=300):
    # a couple of sample records with long string values (e.g. descriptions) truncated — enough
    # to see fields map correctly without each preview carrying multi-KB descriptions.
    out = []
    for r in (rows or [])[:n]:
        if isinstance(r, dict):
            out.append({k: (v[:cap] + "…(+%d more chars)" % (len(v) - cap)
                            if isinstance(v, str) and len(v) > cap else v) for k, v in r.items()})
        else:
            out.append(r)
    return out


_JS_OBJECTS_CALL = re.compile(r"\bjs_objects\s*\(", re.S)


def _fragile_js_objects(code):
    # FINAL code must not LOCATE a JS array by rotating VALUES: js_objects(..., keys=False) (the
    # default) returns key NAMES from the values you pass — those title/id values vanish when the
    # site's postings change, so the call returns nothing and the scraper silently yields 0. The
    # ONLY production-safe form is a single keys=True call with the key names hardcoded. So: any
    # explicit keys=False, or any js_objects() call that doesn't opt into keys=True, is a reject.
    if not code or "js_objects" not in code:
        return None
    if re.search(r"keys\s*=\s*False", code):
        return ("final code calls js_objects(..., keys=False) — that LOCATES the array by the real "
                "VALUES you pass (job titles/ids), which ROTATE when postings change, so it will "
                "return nothing and the scraper will yield 0 next run. keys=False is for DEBUG only. "
                "Delete it: final code is a SINGLE js_objects(text, [..key names..], keys=True) with "
                "the key names you discovered written in as a literal list — no values, no keys=False.")
    if _JS_OBJECTS_CALL.search(code) and not re.search(r"keys\s*=\s*True", code):
        return ("final code calls js_objects without keys=True, so it defaults to keys=False (LOCATE "
                "by value). That depends on rotating job VALUES and will yield 0 when postings change. "
                "Final code must call js_objects(text, [..key names..], keys=True) with the key names "
                "hardcoded as a literal list.")
    return None


def _hardcoded_scraped_values(code, rows):
    # The strongest, most general check against value-rotation fragility: the verify run just
    # produced the REAL records, so if any of their identity values (a job title/id) appears verbatim
    # as a literal in the code, the code is locating/filtering/branching on a VALUE that exists TODAY
    # but vanishes when postings change — it passes verify now and silently yields 0 later. This
    # catches every shape of the trap (js_objects keys=False, `if "<title>" in body`, a hardcoded
    # contains=[...titles], a regex on a specific posting) without having to pattern-match each one.
    if not code or not rows:
        return None
    for r in rows:
        if not isinstance(r, dict):
            continue
        for k in ("job_title", "job_id"):
            v = r.get(k)
            v = v.strip() if isinstance(v, str) else None
            if v and len(v) >= 5 and v in code:
                return (f"final code contains the literal {v!r} — a scraped {k} from the CURRENT "
                        "postings. That value rotates when the site's jobs change, so the line using "
                        "it (a locate/filter/branch) will match nothing next run and the scraper will "
                        "yield 0. It only passes verify now because that posting still exists. Select "
                        "data by KEY NAMES and structure ONLY, never by a specific title/id/text — e.g. "
                        "to pick the right JS chunk, run js_objects(body, [..keys..], keys=True) on each "
                        "and keep the first that returns objects. Remove the hardcoded value.")
    return None


def _bound_context(messages, keep_tail=6):
    # keep system + RECON (messages[:2]) and the last `keep_tail` items FULL; stub older tool
    # results and drop older candidate code so context stays bounded across many iterations
    # (the model's latest attempt carries forward; old verbatim code/logs don't). Items are
    # Responses input items: function_call_output (tool result), function_call (the call +
    # candidate code), and assistant text messages.
    cut = len(messages) - keep_tail
    for m in messages[2:max(2, cut)]:
        t = m.get("type")
        if t == "function_call_output" and m.get("output") != "[earlier result elided]":
            m["output"] = "[earlier result elided]"
        elif t == "function_call":
            m["arguments"] = "{}"  # drop old candidate code
        elif m.get("role") == "assistant" and m.get("content"):
            m["content"] = ""


NO_OPENINGS_SCRAPER = '''import unicodedata
from hitweb import Web
from lxml import html

URL = {url!r}
SELECTOR = {selector!r}
TEXT = {text!r}


def _norm(s):
    return " ".join(unicodedata.normalize("NFKC", s or "").split()).casefold()


def scrape():
    # the careers page states it has no openings: keep checking that statement every run
    doc = html.fromstring(Web().get(URL).text)
    if any(_norm(TEXT) in _norm(" ".join(el.itertext())) for el in doc.cssselect(SELECTOR)):
        yield []
        return
    raise RuntimeError({message!r})
'''


def no_openings_scraper(no_openings):
    """The fixed scraper for a page that states it has no openings: no jobs while the statement is
    there, an error once it is gone, so the site gets onboarded again with real jobs to learn from."""
    return NO_OPENINGS_SCRAPER.format(url=no_openings["url"], selector=no_openings["selector"],
                                      text=no_openings["text"], message=CHANGED_MESSAGE)


def accepts_empty(res, no_openings, code):
    """A verify run with zero records is acceptable only when the explorer verified that the page
    states it has no openings, the scraper checks that statement's element (its selector is in the
    code), and it ran to the end without an error."""
    return bool(no_openings and no_openings.get("selector") and no_openings["selector"] in (code or "")
                and res and res.get("ok") and res.get("complete", True)
                and not res.get("error") and not res.get("rows"))


def generate(rc, max_iters=20):
    client = OpenAI(api_key=config.OPENAI_API_KEY)
    allow = _allow_hosts(rc)
    listing = rc.get("listing") or {}
    detail = rc.get("detail") or {}
    listing_ds = listing.get("data_source")
    detail_ds = detail.get("data_source")
    total_hint = listing.get("total_hint") or 0
    page_size = listing.get("page_size") or 0

    verify_pages = 2  # enough to confirm pagination advances (page 1 -> page 2 differs)
    expect_multi = bool(total_hint and page_size and total_hint > page_size)
    cookie_names = [c.get("name") for c in (rc.get("cookies") or [])]
    no_openings = rc.get("no_openings")
    if no_openings and no_openings.get("url"):
        # nothing to learn a scraper from: store the fixed check instead of running the agent
        code = no_openings_scraper(no_openings)
        verify = run_scraper(code, allow, max_pages=verify_pages)
        if accepts_empty(verify, no_openings, code):
            print(f"[generate] page states it has no openings ({no_openings['text']!r}) — "
                  "stored the fixed no-openings check, no generator agent")
            return {"ok": True, "code": code, "allow_hosts": allow, "verify": verify,
                    "notes": f"the page states it has no openings: {no_openings['text']!r}",
                    "usage": {"model": MODEL, "input": 0, "cached": 0, "output": 0, "calls": 0},
                    "no_openings": no_openings}
        print(f"[generate] the fixed no-openings check failed ({verify.get('error') or 'no result'}) "
              "— falling back to the generator agent")

    def paginates_ok(res, code=None):
        # code is given only for a finalize: an unfinished probe is never accepted as an empty site
        if code is not None and accepts_empty(res, no_openings, code):
            return True, "the page states it has no openings and the scraper yields none"
        if not (res and res.get("ok") and res.get("rows")):
            return False, "no rows or run error"
        if not expect_multi:
            return True, "single-page site, ok"
        if res.get("pages", 0) < 2:
            return False, "only one page fetched — pagination did not advance"
        real = [r.get("job_url") or r.get("job_id") for r in res["rows"]]
        real = [x for x in real if x]  # judge by REAL ids only (ignore rows lacking a stable id)
        # Advancement is about REPEATS, not count: if later pages repeat page 1, the same id
        # appears twice and unique ids collapse toward one page's worth (a full repeat ≈ 50%
        # duplicates). Require >40% dupes before failing, so a lossy-but-distinct run (coverage
        # handles that) or a stray "featured" job that legitimately recurs doesn't trip it. No
        # stable id → can't judge, so don't block; coverage still guards quantity.
        if real and len(set(real)) < len(real) * 0.6:
            return False, "later pages repeat page 1's records — pagination not advancing"
        return True, "pagination advances across pages"

    def coverage(res):
        # Fraction of listed jobs that actually became records. Each listing item should yield ONE
        # record, so rows/page should ≈ page_size; a big shortfall means jobs are being DROPPED
        # (a detail fetch/parse failing for some — a constructed URL hitting the wrong page, or
        # json_ld missing on a backend). Returns None when we can't judge (page_size unknown).
        rows, pages = res.get("rows") or [], res.get("pages") or 0
        # PAGINATED sites only: there one batch ≈ one page of ~page_size. On a single-page site
        # page_size is the TOTAL (e.g. 212) and the model sub-batches (~20/yield) into a verify run
        # capped at max_pages, so the ratio would always read as a huge FALSE shortfall.
        if not (expect_multi and page_size and pages):
            return None
        return (len(rows) / pages) / page_size

    user = {
        "PLAN": rc.get("plan"),
        "site": rc.get("seed_url"),
        "allow_hosts": allow,
        "cookie_names": cookie_names,
        "listing": {
            "data_source": listing_ds,
            "page_size": page_size or None,
            "total_hint": total_hint or None,
            "items_selector": listing.get("items_selector"),
            "pages": [_page_view(c, listing_ds) for c in listing.get("pages", [])],
        },
        "detail": {"data_source": detail_ds,
                   "samples": [_detail_view(c, detail_ds) for c in detail.get("samples", [])[:2]]},
    }
    if no_openings:
        user["NO_OPENINGS"] = no_openings
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "RECON:\n" + json.dumps(user, default=str)[:200000]},
    ]
    last, prev_sig, stuck = None, None, 0
    # model + the three rate buckets, so the run can be priced later. input includes cached
    # (split out — cached bills cheaper); output includes reasoning tokens (billed as output).
    usage = {"model": MODEL, "input": 0, "cached": 0, "output": 0, "calls": 0}
    for step in range(1, max_iters + 1):
        _bound_context(messages)  # stub older turns so context stays under the model limit
        resp = client.responses.create(
            model=MODEL, input=messages, tools=TOOLS,
            parallel_tool_calls=False,  # one action per turn: probe -> see result -> react (no
            #                             double sandbox runs, no repeated "[generator N]" line)
            reasoning={"effort": config.REASONING_EFFORT}
        )
        u = getattr(resp, "usage", None)
        if u:
            usage["input"] += u.input_tokens
            usage["output"] += u.output_tokens
            usage["calls"] += 1
            accumulate_token_details(usage, u)
        calls = [it for it in resp.output if getattr(it, "type", None) == "function_call"]
        text = resp.output_text or ""
        if text:  # store as dict so _bound_context can elide it
            messages.append({"role": "assistant", "content": text})
        if not calls:
            messages.append({"role": "user", "content": "Use run_candidate or finalize."})
            continue
        for tc in calls:
            # function_call must precede its function_call_output in the input list
            messages.append({"type": "function_call", "call_id": tc.call_id,
                             "name": tc.name, "arguments": tc.arguments})
            args = json.loads(tc.arguments)
            if config.SHOW_REASONING:  # reasoning on (dev): step counter + the narration
                _r = args.pop("reason", "")
                print(f"\n\U0001f9e0 [generator {step}/{max_iters}] {_r}" if _r
                      else f"\n[generator {step}/{max_iters}]")
            else:                      # reasoning off (prod): keep the step counter for monitoring
                print(f"\n[generator {step}/{max_iters}]")
            if tc.name == "run_candidate":
                print(f"   → run_candidate ({len(args.get('code') or '')} chars)")
                res = run_scraper(args["code"], allow, max_pages=verify_pages)
                last = (args["code"], res)
                good, why = paginates_ok(res, args["code"])  # FEEDBACK only — run_candidate is the DEBUGGER: it is
                # never judged or counted toward the no-progress breaker. The model probes freely with
                # utility.show() here; verification (and the breaker) happen at finalize.
                print(f"   ⤷ sandbox: ok={res['ok']} pages={res['pages']} "
                      f"rows={len(res['rows'] or [])} pagination_ok={good} | {why}")
                if res.get("error"):  # full traceback to the terminal (not truncated)
                    print("   ┌─ sandbox error ──\n" + res["error"] + "   └─")
                if res.get("logs"):  # utility.show() probes — debugger feedback
                    print("   ┌─ logs ──")
                    for ln in res["logs"][:40]:
                        print("   │ " + ln)
                    print("   └─")
                preview = {
                    "ok": res["ok"],
                    "error": res["error"],
                    "pages_fetched": res["pages"],
                    "row_count": len(res["rows"]) if res["rows"] else 0,
                    "total_hint": total_hint,
                    "checked_first_pages_only": verify_pages,
                    "pagination_ok": good,
                    "note": why,
                    "logs": (res.get("logs") or [])[-40:],
                    "rows_sample": _trim_sample(res["rows"]),
                }
                if not preview["row_count"] and res.get("ok"):
                    preview["hint"] = ("200 but 0 rows — do NOT guess (cookies/impersonate/another "
                        "selector). DEBUG first: add utility.show() probes and re-run — show('body', "
                        "r.text) (are the jobs even IN this response? if not, they come from a "
                        "network_call/API, not this page — a #fragment url is client-side only), "
                        "show('items', elements) (count=0 = wrong selector OR jobs not in this "
                        "response). READ the logs to see WHERE it breaks, then fix THAT."
                        + (f" Only if the jobs ARE in the response but empty, suspect a missing "
                           f"session (recon captured cookie(s) {cookie_names}): on ONE reused "
                           f"web=Web(), GET the listing page first, THEN the data endpoint."
                           if cookie_names else ""))
                # NOTE: coverage is judged at finalize ONLY — a PROBE deliberately yields a few
                # records, so warning about it here just sends the model chasing phantom "drops".
                messages.append({"type": "function_call_output", "call_id": tc.call_id,
                                 "output": json.dumps(preview)[:8000]})  # truncated for the llm
            elif tc.name == "finalize":
                print(f"   → finalize ({len(args.get('code') or '')} chars)")
                fragile = _fragile_js_objects(args.get("code"))
                if fragile:
                    # static reject BEFORE the sandbox: the code would pass verify today (values
                    # still present) but break the next time postings rotate. Cheaper to bounce here.
                    print(f"   ✗ rejected (static): {fragile}")
                    sig = ("fragile_js_objects",)
                    stuck = stuck + 1 if sig == prev_sig else 0
                    prev_sig = sig
                    rej = {"rejected": True, "reason": fragile}
                    if stuck:
                        rej["no_progress"] = (f"SAME rejection {stuck + 1}x in a row — a 3rd identical "
                                              "rejection ends the run.")
                    messages.append({"type": "function_call_output", "call_id": tc.call_id,
                                     "output": json.dumps(rej)})
                    if stuck >= 2:
                        print("   ⚠ no progress (3 identical finalize rejections) — stopping early")
                        break
                    continue
                verify = run_scraper(args["code"], allow, max_pages=verify_pages)
                good, why = paginates_ok(verify, args["code"])
                cov = coverage(verify)
                if good and cov is not None and cov < 0.5:  # don't ship a probe-shaped scraper
                    good = False
                    why = (f"only ~{len(verify['rows']) // max(verify['pages'], 1)} record(s) per "
                           f"page but each listing page has page_size={page_size}. This is still "
                           "probe-shaped: build the FULL scraper — for EACH listing page, yield "
                           "ALL of that page's records as ONE batch (not a few, not per-record), "
                           "and loop pagination over every page. (Only if you already yield every "
                           "item and the count is still short is it a real detail-fetch drop.)")
                # storage gate (LOOSE): a record is only saved if it has BOTH a non-empty title and
                # description. Individual rows legitimately miss one and get dropped — that's fine.
                # But if EVERY row fails, nothing would ever reach the db (the scraper looks healthy
                # at onboard, then silently saves 0 at exec). Reject only that all-drop case.
                if good and verify.get("rows"):
                    survive, dropped = normalize(verify["rows"], "verify", rc.get("seed_url"))
                    if not survive:
                        good = False
                        why = (f"all {dropped} record(s) were dropped by the storage rules — every "
                               "one is missing a title or description, so NOTHING would be saved. A "
                               "record needs BOTH a non-empty title AND description. If the listing "
                               "rows lack descriptions, FETCH each job's detail page and merge the "
                               "description in. If the site has no descriptions ANYWHERE, it cannot "
                               "be onboarded.")
                # value-rotation gate: reject code that hardcodes a scraped title/id (passes today,
                # yields 0 once postings change). Uses the verify rows as ground truth.
                if good and verify.get("rows"):
                    hv = _hardcoded_scraped_values(args["code"], verify["rows"])
                    if hv:
                        good = False
                        why = hv
                last = (args["code"], verify)
                print(f"   ⤷ finalize verify: ok={verify['ok']} pages={verify['pages']} "
                      f"rows={len(verify['rows'] or [])} pagination_ok={good} | {why}")
                if verify.get("error"):
                    print("   ┌─ sandbox error ──\n" + verify["error"] + "   └─")
                if good:
                    print("   ✓ accepted")
                    return {"ok": True, "code": args["code"], "notes": args.get("notes", ""),
                            "allow_hosts": allow, "verify": verify, "usage": usage,
                            "no_openings": (no_openings if accepts_empty(verify, no_openings, args["code"])
                                            else None)}
                print(f"   ✗ rejected: {why}")
                # the no-progress breaker lives HERE (not run_candidate): a finalize is the model
                # SAYING it's done, so an IDENTICAL finalize rejection repeated is real no-progress.
                err = (verify.get("error") or "").strip()
                err_sig = err.splitlines()[-1][:200] if err else why[:160]
                sig = (len(verify.get("rows") or []), good, err_sig)
                stuck = stuck + 1 if sig == prev_sig else 0  # consecutive identical finalize rejections
                prev_sig = sig
                rejection = {"rejected": True, "reason": why, "error": verify["error"]}
                if stuck:
                    rejection["no_progress"] = (f"SAME finalize rejection {stuck + 1}x in a row — you "
                        "are fixing nothing. Change something FUNDAMENTAL or STOP; one more identical "
                        "rejection ends the run.")
                messages.append({"type": "function_call_output", "call_id": tc.call_id,
                                 "output": json.dumps(rejection)[:8000]})  # truncated for the llm
        if stuck >= 2:  # 3 identical FINALIZE rejections in a row — bail instead of burning iterations
            print("   ⚠ no progress (3 identical finalize rejections) — stopping early")
            break
    good, _ = paginates_ok(last[1]) if last else (False, "")
    reason = ("no progress — 3 identical finalize rejections" if stuck >= 2
              else f"max_iters={max_iters} reached")
    print(f"[generate] finished without finalize — ok={good} ({reason})")
    return {"ok": good, "code": last[0] if last else None,
            "notes": reason, "allow_hosts": allow,
            "verify": last[1] if last else None, "usage": usage}
