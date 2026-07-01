import re
import json
from urllib.parse import urlparse
from bs4 import BeautifulSoup, Comment
from openai import OpenAI
from job_scraper import config
from job_scraper.usage import accumulate_token_details
from job_scraper.runner import run_scraper
from job_scraper.normalize import normalize

MODEL = config.GENERATOR_MODEL

CANONICAL = [
    "job_title", "job_id", "location",
    "job_description", "job_url",
]

SYSTEM = """You write a Python web scraper for ONE website, from recon already gathered for you.
Work THE FLOW below in order; each step points to a section in REFERENCE for the details.

You are AUTONOMOUS — there is NO human to talk to. NEVER ask questions or for confirmation
("Would you like…", "Shall I proceed?"); no one will answer and the run just stalls. Every turn, ACT. run_candidate is your DEBUGGER — run
code and READ its logs as often as you need to understand the data; it is NEVER judged, so iterate
freely (probe, fix, re-run). Call finalize ONLY when you believe the scraper is correct: it VERIFIES
the code and, if it fails, REJECTS with a reason — fix THAT and finalize again. Re-finalizing the SAME
failing code ends the run on the no-progress breaker (3 identical rejections), so each finalize must
change something real.

========== THE FLOW ==========
1. READ & CROSS-CHECK [INPUTS]. Read the PLAN, then check it against the RECON captures — the
   captured calls/responses are GROUND TRUTH, the plan is only advice. If a step is missing a
   param or names the wrong field/selector/url, CORRECT it from the capture.
2. PROBE FIRST [DEBUG] — do NOT write the full scraper yet. Your FIRST run_candidate is a small
   probe: fetch ONE listing page + ~3-5 job details, NO pagination loop, with utility.show() at
   EVERY checkpoint, AND yield those few finished records (a probe still `yield`s — show() alone
   produces 0 rows and proves nothing emits). Run it, then READ the logs to VALIDATE: your
   selectors HIT, the values are right, and one full sample record looks correct. Never guess
   (cookies, impersonate, another selector) before you have LOOKED at the data.
3. BUILD THE FULL SCRAPER — ONLY once the probe's data is visibly aligned. Add the pagination
   loop [PAGINATION], fetch+merge each job's detail page [DETAIL], and map every record [OUTPUT].
   Keep the show() probes until it is solid; if anything is empty/wrong, go back to step 2.
4. FINALIZE. run_candidate runs only your first few pages and reports pagination_ok (does the
   loop reach genuinely NEW records) — still write the FULL loop; production fetches every page.
   When records map correctly and pagination_ok is true, remove the show() probes, HARDEN the
   loop per the RESILIENCE section (guard each record and each page so one bad row/page can't
   sink the whole run), and call finalize. Never finalize code whose pagination does not advance.

========== REFERENCE ==========

INPUTS — a PLAN plus the RECON DATA it was built from:
- PLAN: a step-by-step recipe from THIS site's real responses — pagination, the listing
  response format, where the job items are, which fields come from the listing vs the detail
  page, whether detail pages must be fetched. Steps may carry a "note" caveat. It is a
  SUGGESTION from the same captures you can see — cross-check and correct it; the captures are
  ground truth, the plan is advice.
- `listing` and `detail` each have a `data_source` saying WHERE the job data lives and which
  channel to implement:
    * "network_call": data comes from an API. You get the captured network_calls — each with
      index, method, the COMPLETE url, headers, body, and a parsed response (.format +
      .items_excerpt, a trimmed view of the WHOLE body: arrays show their first few items +
      "(+N more)"; html-valued fields show lean html). Page html is omitted.
    * "page": data is in the page itself. You get page_html, json_ld (a preview of the page's
      parsed JSON-LD), and items_selector. network_calls are omitted.
  listing.pages[] are the listing pages in order (one page = no pagination); detail.samples[]
  are two real job pages. Use data_source to pick the channel; use the captures for the EXACT
  request to send and what to parse.

CONTRACT — define a SYNCHRONOUS generator scrape() (`def`, NOT `async def` — no asyncio) that
YIELDS batches, each a list[dict] of job records. Do NOT return one big list. ONLY define
scrape() — never run it yourself (no `scrape()`, `list(scrape())`, `for x in scrape()`). The
HOST calls it once and consumes the yields; your show() probes print while it does, so calling
it yourself is pointless and is stripped before exec. If a run shows your logs but a traceback
inside scrape() — that is the host running you correctly; FIX the exception, you were not "run
directly". The host saves each batch as it is yielded, so yield as you go (bounded memory,
survives timeouts). One yielded batch == one "page" to the verifier, so:
  * paginated listing: fetch a page, build ALL its records, yield them as ONE batch, then move
    to the next page. Do NOT yield per record — fragmenting a page into many small batches makes
    pagination look stalled (the verifier reaches its page cap while still inside page 1).
  * all jobs in ONE response (no pagination): yield in batches of ~20 — NOT one batch per record
    (the verifier caps the run at a few pages, so per-record yielding makes it see only a couple
    of records and look broken) and NOT one giant batch (that fetches EVERY detail before the
    first yield). ~20 per batch keeps the verify run small AND representative.

TRANSPORT — only the `hitweb` toolkit (NO httpx / requests / urllib / playwright / browser):
    from hitweb import Web
    web = Web()                       # plain HTTP; REUSE one instance — it keeps cookies
    r = web.get(url, headers={...}, params={...})
    r = web.post(url, json={...}, data={...}, headers={...})
    r.text   r.json()   r.status   r.ok
  Web() already handles the egress proxy, per-request timeout, and retries/backoff on
  timeouts / 429 / 5xx — do NOT write retry loops. If plain Web() is blocked (403 / empty /
  bot wall), use web = Web(impersonate="chrome") (real Chrome TLS/JA3, still browserless).
  Importable: standard library, hitweb, utility, lxml, parsel — nothing else. Egress is locked
  to an allowlist; other hosts fail closed.

HELPERS — the `utility` toolkit (call each as utility.<name>):
- show(label, value): your debugger; probe any value at every checkpoint — its compact, type-aware
  view comes back to you as `logs` (the view detail + the order to probe in are in DEBUG).
- loads(text): tolerant JSON load that faithfully repairs invalid JSON (e.g. JSON-LD with raw
  unescaped HTML in "description") — use it for any JSON body instead of json.loads. Give it JSON
  TEXT, never a whole HTML page.
- js_objects(text, contains, keys=False): reads jobs baked into a JS bundle/chunk (recon shows the
  source as format "js_embedded_data") — a JS OBJECT LITERAL, NOT JSON (unquoted keys + `backtick`
  strings), which loads()/json.loads CANNOT read. `contains` is a LIST of strings used in TWO steps —
  the first is DEBUG-ONLY (while probing), the second is the ONLY one that belongs in final code:
    1. keys=False (default) — DEBUG ONLY, never in final code: LOCATE the array by passing a few real
       VALUES you can see right now (e.g. job titles). It returns that array's KEY NAMES so you learn
       the schema. Those VALUES rotate when postings change, so a keys=False call WILL break later.
    2. keys=True — this is what your FINAL code calls, exactly ONCE: EXTRACT by passing the KEY NAMES
       you learned in step 1, now HARDCODED as a literal list. It returns the OBJECTS (list of dicts).
  Keys are STABLE across deploys/postings; title/id VALUES rotate. So: use keys=False ONLY to discover
  the schema during DEBUG, then DELETE that call — final code is a SINGLE js_objects(text, [..key
  names..], keys=True) with the key names written in as literals, and ZERO keys=False calls and ZERO
  hardcoded values. ALWAYS show() the result and CONFIRM it is the jobs.
- jobposting(html): returns a page's JobPosting JSON-LD by scanning ALL <script application/ld+json>
  blocks and selecting by @type — use THIS for detail-page JSON-LD; do NOT hand-pick one <script>
  and loads() it (the JobPosting is often not the first block).
- enc(value): percent-encode ONE URL path piece built from scraped data, so a '/'/space/'&' in it
  can't corrupt the path and silently fetch the WRONG page (a frequent cause of missing
  descriptions). Wrap each data-derived path piece; NEVER build it with a bare f-string.

REPLAY (data_source "network_call") — the captured network_call IS the request that works;
reproduce it COMPLETELY:
- Copy the ENTIRE url with EVERY query param, the full POST body, and the meaningful headers
  (e.g. 'X-Requested-With: XMLHttpRequest', 'Accept', 'Content-Type') verbatim — they are often
  REQUIRED for the endpoint to return data.
- Do NOT hand-shorten the url or drop params that look empty or irrelevant (e.g. `&fc=&fl=`,
  `SearchType=5`, module-name params). Many endpoints return EMPTY results (blank result/filters
  arrays) when ANY expected param is missing — keep them all, even blank ones.
- A HASHED url ROTATES: a captured url whose path/filename carries a content hash or build id (e.g.
  /assets/index-<hash>.js) will be DIFFERENT after the site's next deploy, so a hardcoded one WILL
  404 and yield 0 — never embed the captured hash, even as a fallback. Take its PATTERN — the same
  path shape with the hash part wildcarded — then GET the page and find EVERY url in its head matching
  that pattern (any hash; check <script src> AND <link href>/preload). Do NOT try to
  guess WHICH one holds the data: fetch them ALL, parse each fetched BODY (a JS chunk -> js_objects),
  and use the one whose body actually yields the jobs. Parse the FETCHED bodies, never the page (the
  page only lists the candidates).
- PICK the right body by STRUCTURE, never by a scraped VALUE. To choose among the fetched chunks,
  run js_objects(body, [..key names..], keys=True) on EACH and keep the first that returns objects —
  do NOT pre-filter chunks with `if "<a job title>" in body` or any other hardcoded title/id/text. A
  VALUE-based test (a specific title, id, or description string in an `if`, `in`, regex or filter) is
  the SAME rotation trap as a keys=False locate: it passes verify today and silently yields 0 the
  moment postings change. RULE: no scraped VALUE may ever appear as a literal in final code or gate
  control flow — only KEY NAMES and structure may.
- DYNAMIC TOKENS you'll see TRUNCATED in the body ("…(+N more chars)") — __VIEWSTATE,
  __EVENTVALIDATION, CSRF/anti-forgery tokens — are session-bound and CANNOT be replayed stale.
  GET the page first on the reused web=Web(), harvest the FRESH values from its hidden inputs
  (parse <input name="__VIEWSTATE" value="...">), then POST them with the page param you vary.
- Between pages, change ONLY the page field; everything else stays identical.

PAGINATION — fetch every job, without inventing pagination the site lacks:
- Build the loop on the REPEATING request — the one whose url/params recur across listing.pages
  with only a page value changing. Replay its full url+params+headers, varying only that page
  value to walk 1,2,3,…. Page 1 is sometimes a different endpoint that ignores the page value
  and returns page 1 forever; loop on the repeating one (it serves every page, including page 1).
- Apply the page increment the PLAN specifies; if unsure, DIFF the consecutive captured requests
  yourself. NEVER assume "offset += page_size": a field named 'offset' may be a 0-based PAGE
  INDEX (step +1). Match exactly what changed; keep paired fields in sync.
- Loop until a page returns no items. Raising a limit (e.g. 100) is fine ONLY if the page-index
  semantics still hold — verify page 2's records differ from page 1's. Infinite scroll / "load
  more" → repeat that action until nothing new loads. All jobs in ONE response with no further
  pages → one request is correct; don't fabricate.

PARSE — find the jobs field yourself from .items_excerpt; do NOT assume keys:
- json: call response.json(). If items_excerpt is an ARRAY (starts `[`), the response IS the
  job list — iterate it DIRECTLY (don't .get() a list). If an OBJECT (`{`), read the field
  holding the job objects. If that field's VALUE is an HTML STRING (lean html in the excerpt,
  not a JSON array), take data[field] and parse THE STRING with lxml/parsel + items_selector —
  don't html-parse the raw JSON text (its markup is escaped).
- html: parse response.text with lxml/parsel; NEVER response.json().
- HTML extraction: the plan's items_selector is a SUGGESTION and may be stale/wrong. VERIFY it
  against the provided page_html (a trimmed view of the real page — structure + class names are
  visible) and your probe's show("items", ...); if it matches nothing, find the REAL selector by
  reading the page_html yourself. Then read page_html to write per-field sub-selectors and
  iterate ALL matches. Use only selectors/keys actually present in the provided page_html /
  items_excerpt — invent nothing.

DETAIL — merge listing + detail (the norm, not the exception). The listing usually gives
job_url, id, title, and location; the FULL description usually lives ONLY on each job's own
page. COMPARE the listing fields against detail.samples: if detail exposes canonical fields the
listing lacks (the description almost always does), you MUST fetch each job's detail and merge
into the same record. Skip detail ONLY if the listing already carries every needed field (e.g. a
rich JSON listing API).
- Derive each detail URL from a listing field (id/slug) so it MATCHES what recon visited: the
  page_url pattern when detail.data_source='page', the per-job network_call url pattern when
  'network_call'. Do NOT grab a listing field like apply_url/applyUrl pointing to an EXTERNAL
  apply/login host — it isn't the content page and isn't allowlisted (the fetch fails closed).
  The host/shape you fetch must equal detail.samples'.
- When ANY path piece is built from data (a title/slug), wrap it in utility.enc(value), NEVER a
  bare f-string (see HELPERS for why). Then CONFIRM the fetched page is the right job (title/id
  matches the listing) before trusting it.
- CONFIRM what the detail fetch returned, then parse — do NOT assume a format:
    * HTML: parse with lxml/parsel. For JSON-LD, call utility.jobposting(response.text) — it
      returns the JobPosting object by scanning ALL <script type="application/ld+json"> blocks and
      picking the one whose @type is JobPosting. A page often has SEVERAL ld+json blocks
      (Organization, BreadcrumbList, WebSite…) and JobPosting is usually NOT the first — never just
      take script #1 (that is the #1 cause of an empty description). If it returns None, use
      detail-page selectors. (`json_ld` in detail.samples is that block already parsed FOR you as a
      preview — it is NOT a key on the live response; never write loads(response.text).get("json_ld").)
    * JSON: use response.json()/utility.loads(response.text) and read fields off it.
- The DESCRIPTION must be the job's COMPLETE body. The JD is frequently broken into several
  labelled sections (Responsibilities, Requirements/Qualifications, Experience, Benefits/Perks,
  What you'll do, About the role…), and these are all PART OF the description:
    * In HTML: take the element that contains ALL of those sections (the whole content region),
      not just one section.
    * In JSON / JSON-LD: when the body is spread across SEPARATE fields (e.g. description,
      requirements, responsibilities, qualifications, benefits, niceToHave…), FETCH each of those
      fields and CONCATENATE them, in reading order, into the single job_description value (join
      with blank lines so the sections stay readable). Do not emit them as separate keys — they
      have no canonical key (see OUTPUT); the goal is one complete description, not many fields.
  When in doubt, prefer the BROADER selection — pulling in a little extra surrounding detail is
  fine; a partial/truncated description is NOT. Only avoid obvious page chrome
  (nav/header/footer/cookie).
- Yield per the CONTRACT: ONE batch per listing page (all that page's finished records
  together, after their detail fetches) — never per record. Batches of ~20 apply only when all
  jobs arrive in a single response.

COOKIES, TOKENS & NONCES — a LAST RESORT (stale hardcoded credentials rot and force regeneration):
- FIRST try with NO cookies — just the recon headers and exact body/params. Most endpoints work.
- If blocked, prime a FRESH session on ONE reused web=Web(): GET the page that sets cookies (the
  listing/search page), THEN call the data endpoint on the SAME web (it carries them
  automatically). A 200 returning ZERO results — not an error — COUNTS as blocked when recon
  captured a session cookie; prime before concluding "no jobs".
- Still blocked: try Web(impersonate="chrome").
- The same rule applies to any SESSION- or TIME-BOUND credential recon happened to capture, not just
  cookies: auth tokens / bearer JWTs (an `authorization:` header/param), CSRF/anti-replay nonces (in
  a body or query), and API/access tokens embedded in the endpoint URL. If a header/param/URL segment
  looks random/opaque (base64/hex, or a JWT with an embedded expiry) rather than a stable public id,
  it likely rotates — a replayed value returns 401/403 or an empty 200 (which COUNTS as blocked), so
  do NOT hardcode it. Instead extract the CURRENT value at runtime from the priming GET (let cookies/
  tokens be set by that request, or read the nonce/token from the page HTML/inline JS), then use it in
  the call. A stable, public, non-expiring identifier (e.g. a numeric company/board id) is fine to hardcode.
- Likewise do NOT hardcode a captured HTML/JSON SNAPSHOT of the page as a fallback — it goes stale the
  same way. If the live fetch is blocked, prime/impersonate and refetch; never parse a baked-in copy.

OUTPUT — emit each record using ONLY these canonical keys:
{fields}. job_url is the canonical URL of the job's public posting page. Do NOT invent or add any
other key — fields not in this list are NOT stored, so don't spend effort scraping them. Leave a
canonical key out/null if the site lacks it.

EXCEPTION — location is OPTIONAL but HIGH PRIORITY. It is the job's physical place of work — a
city, region/state, or country (e.g. "Paris", "Austin, TX", "Bengaluru, India"). A real place is
what matters most:
- PREFER the actual place, and keep it EXACTLY as the page writes it — including any working-style
  note attached to it. "London (Remote)", "Paris · Hybrid", "Austin, TX – On-site" are all good
  locations: the city is there, so emit the whole string as-is. Do not reformat, expand,
  abbreviate, or swap a town for a bigger nearby city.
- A real place ALWAYS WINS over a working-style badge. Words like Remote, Hybrid, On-site,
  Distributed (and scope words like Global, Worldwide, US Only) describe HOW someone works, not
  WHERE — so never let one stand in as the location when the page also shows an actual city/region
  for that job. ONLY when the page gives no real place at all and a working-style/scope word is the
  only thing on offer, emit that word as the location (it is all there is).
- Use the place THIS job states — never a different or guessed one. Do not carry a location over
  from another job or a page default, and do not infer a city the page does not show. If a job
  lists SEVERAL places, give each separated by " | " (e.g. "Austin, TX | Remote") so they do not
  merge into one ambiguous string.
- Look BEYOND a labelled "Location/Lieu" field. The place is often unlabelled — in the job title
  ("Sales Manager – Austin"), a heading, near the team/department, by a map/"view on map" link, or
  inside the description. Check there before concluding a job has no location.

RESILIENCE (harden the FINAL version) — production runs forever and unattended, so one bad row
or one bad page must NEVER sink the whole scrape. Real listings carry the occasional non-job row
(a header, a spacer, an ad, a "no results" row), and any single page can fail transiently (a
5xx, a truncated body). Once the probe is solid and you build the full loop, make these SKIP,
not crash:
- PER RECORD: wrap each item's field extraction in try/except and `continue` past one that
  throws. Never index blindly — `cssselect("td a")[0]` on a row that isn't a job raises
  IndexError and aborts the ENTIRE run, discarding the hundreds of good records you already
  yielded. Pull the title/link defensively and skip the item if it is absent.
- PER PAGE: wrap each page's fetch+parse in try/except; if one page throws, skip to the next (or
  stop cleanly). The host saves every batch the moment you yield it, so a late failure costs only
  that one page — not the records before it.
- Guard NARROWLY — never one blanket try/except around the whole scrape. A catch-all hides a
  wrong selector: if EVERY row throws you silently yield 0 and it looks like an empty site. These
  guards are for the OCCASIONAL bad row/page; if everything fails, that is a real bug to FIX, not
  to swallow. Add the guards only when you finalize — during DEBUG let exceptions surface so you
  SEE where it breaks.
- Yield only records whose required fields (title + description) are present; skip an item
  missing them rather than emit a half-record.

DEBUG — probe in order with utility.show() (its view comes back to you as `logs`; see HELPERS):
  - the fetch: show("status", r.status), show("body", r.text) — did it return data, and are the
    jobs even IN this response? If not, the data comes from a network_call/API, not this page
    (a #fragment url is client-side only) — replay THAT, don't parse a page that lacks the jobs.
  - the match: show("items", elements) — COUNT is the key signal. count=0 = your selector/key
    matched nothing, or the jobs aren't in this response — NOT an empty site. (XPath
    [@class='foo'] is an EXACT match and misses class='foo bar' — prefer .css('.foo').)
  - each field + the sample: show("title", title), show("sample", record) — confirm the sample
    job looks RIGHT before trusting it.
Re-run, READ `logs` to see exactly WHERE the data stops flowing, fix THAT step, repeat.
""".replace("{fields}", ", ".join(CANONICAL))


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

    def paginates_ok(res):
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
                good, why = paginates_ok(res)  # FEEDBACK only — run_candidate is the DEBUGGER: it is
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
                good, why = paginates_ok(verify)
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
                            "allow_hosts": allow, "verify": verify, "usage": usage}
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
