import json
import re
from urllib.parse import quote, urlencode

# JSONP padding: an optional /**/ comment then callbackName( ... ). Specific enough that plain
# JSON/JSON-LD (which starts with { or [) never matches.
_JSONP = re.compile(r"^\s*(?:/\*\*/\s*)?[\w$.\[\]]+\s*\((.*)\)\s*;?\s*$", re.S)


def show(label, value, n=400):
    # debugger-style probe: print a compact, type-aware view of an intermediate value so
    # the generator can SEE what its code is actually operating on at each checkpoint. The
    # COUNT of a list is the key signal: 0 means the selector/key matched nothing (the data
    # is there, the selector is wrong) — not that the site is empty. Captured back as `logs`.
    t = type(value).__name__
    if value is None:
        body = "None"
    elif isinstance(value, str):
        body = f"len={len(value)} | {value[:n]!r}"
    elif isinstance(value, (list, tuple)):
        head = value[0] if value else None
        tag = getattr(head, "tag", None)  # lxml/parsel element → show its tag
        h = f"<{tag}>" if tag else repr(head)
        body = f"count={len(value)} | [0]={h[:n]}"
    elif isinstance(value, dict):
        body = f"keys={list(value.keys())[:40]} | {repr(value)[:n]}"
    else:
        body = repr(value)[:n]
    print(f"[show] {label}: <{t}> {body}", flush=True)


def enc(value):
    # percent-encode ONE path piece built from scraped data so a '/', space or '&' inside it
    # can't corrupt the URL path (they become %2F/%20/%26) and silently fetch the WRONG page.
    # Build the URL in whatever shape the site uses — path, query, id position are all yours —
    # just wrap each DATA-derived piece:  f"{base}/de/job/{utility.enc(title)}-{city}/{job_id}"
    # Encoding MUST happen here at construction: once the URL is a string, a data '/' is
    # indistinguishable from a path separator and nothing downstream (hitweb) can fix it.
    return quote(str(value), safe="")


def _ld_blocks(html):
    # extract the raw text of every <script type="application/ld+json"> block. Prefer lxml (robust
    # to attribute quoting/order/case and malformed markup); fall back to regex only if lxml fails.
    try:
        from lxml import html as _lh
        xp = ('//script[contains(translate(@type,'
              '"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz"),"ld+json")]/text()')
        return _lh.fromstring(html or "").xpath(xp)
    except Exception:
        return re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', html or "", re.S | re.I)


def jobposting(html):
    # Return the JobPosting JSON-LD object from an HTML page, or None. Pages routinely embed
    # SEVERAL <script type="application/ld+json"> blocks (Organization, BreadcrumbList, WebSite...)
    # and the JobPosting is frequently NOT the first — so scan ALL of them and pick by @type rather
    # than blindly taking script #1 (the usual cause of an empty description). Handles a block that
    # is a single object, a list of objects, or wraps them under @graph; uses the tolerant loads().
    for raw in _ld_blocks(html):
        try:
            data = loads(raw.strip())
        except Exception:
            continue
        if isinstance(data, dict) and isinstance(data.get("@graph"), list):
            nodes = data["@graph"]
        elif isinstance(data, list):
            nodes = data
        else:
            nodes = [data]
        for node in nodes:
            if isinstance(node, dict):
                t = node.get("@type")
                if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                    return node
    return None


def _repair_at(text, e):
    # fix exactly the spot json.loads tripped on: a raw control char, or a stray unescaped
    # quote inside a string (e.g. raw HTML dumped unescaped into a JSON-LD "description").
    # A real string-closing quote is always followed by a structural char (,:}]); anything
    # else is content, so escape it.
    pos, msg = e.pos, e.msg
    if 0 <= pos < len(text) and text[pos] in "\n\r\t":
        return text[:pos] + {"\n": "\\n", "\r": "\\r", "\t": "\\t"}[text[pos]] + text[pos + 1:]
    if msg.startswith("Expecting ',' delimiter") or msg.startswith("Expecting ':' delimiter"):
        q = text.rfind('"', 0, pos)  # the quote that wrongly closed the string
        if q > 0 and text[q - 1] != "\\":
            return text[:q] + "\\" + text[q:]
    return None


def loads(text):
    # tolerant JSON load: parse; on each JSONDecodeError fix ONLY the spot the parser tripped
    # on and retry — a waterfall of minimal repairs until it parses (or we give up). Faithful:
    # it just escapes stray quotes/control chars, never restructures, so values stay intact
    # (unlike generic repair libs that resync and truncate/garble).
    if text:  # JSONP? strip the callback(...) wrapper, then parse/repair the inner JSON
        m = _JSONP.match(text)
        if m:
            text = m.group(1).strip()
    for _ in range(5000):
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            fixed = _repair_at(text, e)
            if fixed is None or fixed == text:
                raise
            text = fixed
    return json.loads(text)
