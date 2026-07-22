import json
import re
from urllib.parse import quote, urlencode
from lxml import html as _lh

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


def inner_html(el):
    # Serialize an element's INNER HTML (children + text) so the description keeps its formatting.
    # Accepts an lxml element or a parsel Selector. Storage sanitizes the markup later.
    node = getattr(el, "root", el)  # parsel Selector -> its underlying lxml node
    out = node.text or ""
    for child in node:
        out += _lh.tostring(child, encoding="unicode")
    return out.strip()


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


def _match_bracket(s, start):
    # s[start] is an opening bracket; scan to its match, tracking nested []{} and SKIPPING string
    # literals ('...', "...", `...`) with escapes, so brackets inside strings don't break matching.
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


def _iter_js_arrays(s):
    # yield every [{...}] array-of-objects literal in order (string-aware bracket matching).
    i = 0
    while True:
        start = s.find("[{", i)
        if start == -1:
            return
        end = _match_bracket(s, start)
        if end == -1:
            i = start + 1
            continue
        yield s[start:end + 1]
        i = end + 1


def _coerce(tok):
    if tok in ("true", "false"):
        return tok == "true"
    if tok in ("null", "undefined", ""):
        return None
    try:
        return int(tok)
    except ValueError:
        pass
    try:
        return float(tok)
    except ValueError:
        pass
    return tok


def _parse_js_literal(s):
    # mini recursive-descent parser for the JS-object-literal subset that bundles embed: unquoted
    # keys, '...'/"..."/`...` strings (backticks keep newlines), nested arrays/objects, trailing
    # commas. Returns Python value(s); best-effort, never raises on minor oddities.
    n = len(s)

    def skip_ws(i):
        while i < n and s[i] in " \t\r\n":
            i += 1
        return i

    def parse_string(i):
        q, i, out = s[i], i + 1, []
        while i < n:
            c = s[i]
            if c == "\\":
                nxt = s[i + 1] if i + 1 < n else ""
                if nxt == "u" and i + 6 <= n:
                    try:
                        out.append(chr(int(s[i + 2:i + 6], 16)))
                        i += 6
                        continue
                    except ValueError:
                        pass
                if nxt == "x" and i + 4 <= n:
                    try:
                        out.append(chr(int(s[i + 2:i + 4], 16)))
                        i += 4
                        continue
                    except ValueError:
                        pass
                out.append({"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f",
                            "\n": ""}.get(nxt, nxt))
                i += 2
                continue
            if c == q:
                return "".join(out), i + 1
            out.append(c)
            i += 1
        return "".join(out), i  # unterminated -> best effort

    def parse_key(i):
        i = skip_ws(i)
        if i < n and s[i] in "\"'`":
            return parse_string(i)
        j = i
        while j < n and (s[j].isalnum() or s[j] in "_$"):
            j += 1
        return s[i:j], j

    def parse_value(i):
        i = skip_ws(i)
        if i >= n:
            return None, i
        c = s[i]
        if c == "{":
            return parse_object(i)
        if c == "[":
            return parse_array(i)
        if c in "\"'`":
            return parse_string(i)
        j = i
        while j < n and s[j] not in ",}]: \t\r\n":
            j += 1
        return _coerce(s[i:j].strip()), j

    def parse_array(i):
        i, arr = i + 1, []
        while i < n:
            i = skip_ws(i)
            if i >= n or s[i] == "]":
                return arr, i + 1
            if s[i] == ",":
                i += 1
                continue
            val, i = parse_value(i)
            arr.append(val)
        return arr, i

    def parse_object(i):
        i, obj = i + 1, {}
        while i < n:
            i = skip_ws(i)
            if i >= n or s[i] == "}":
                return obj, i + 1
            if s[i] == ",":
                i += 1
                continue
            key, i = parse_key(i)
            i = skip_ws(i)
            if i < n and s[i] == ":":
                i += 1
            val, i = parse_value(i)
            obj[key] = val
        return obj, i

    val, _ = parse_value(0)
    return val


def _array_objects(arr):
    # split an array literal into its top-level object literals (string-aware brace matching).
    out, i = [], arr.find("{")
    while i != -1:
        end = _match_bracket(arr, i)
        if end == -1:
            break
        out.append(arr[i:end + 1])
        i = arr.find("{", end + 1)
    return out


def js_objects(text, contains=None, keys=False):
    # Read a JS-embedded array-of-objects (NOT JSON: unquoted keys, `backtick` strings) into dicts.
    # `contains` is a LIST of strings, used in TWO steps:
    #   keys=False (default): LOCATE the array by SUBSTRING — pass a few real VALUES you can see
    #     (e.g. job titles). Returns that array's KEY NAMES (list[str]) so you learn its schema.
    #   keys=True: EXTRACT — pass those KEY NAMES. Scores EVERY array by how many of them appear as
    #     object KEYS (averaged per object) and returns the best array's OBJECTS (list[dict]). Keys
    #     are STABLE across deploys/postings; values are NOT — so final code uses keys=True with key
    #     names, never hardcoded values. Without contains, the LARGEST array. Returns [] if none.
    markers = list(contains) if isinstance(contains, (list, tuple)) else ([contains] if contains else [])
    best, best_score = None, 0.0
    for arr in _iter_js_arrays(text or ""):
        if not markers:
            if best is None or len(arr) > len(best):
                best = arr
            continue
        if keys:  # EXTRACT: avg number of `marker:` KEYS present per object (robust density)
            objs = _array_objects(arr)
            if not objs:
                continue
            hits = sum(sum(1 for m in markers
                           if re.search(r"""[,{\s"']%s["']?\s*:""" % re.escape(m), o)) for o in objs)
            score = hits / len(objs)
        else:     # LOCATE: how many marker VALUES appear anywhere in the array text
            score = sum(1 for m in markers if m in arr)
        if score > best_score:
            best, best_score = arr, score
    if not best:
        return []
    objs = _parse_js_literal(best)
    objs = [v for v in objs if isinstance(v, dict)] if isinstance(objs, list) else []
    if not objs:
        return []
    if keys:
        return objs  # EXTRACT step -> the data
    found = list(objs[0].keys())  # LOCATE step -> report the schema
    print("[js_objects] located array with %d objects | keys: %s -- now extract with keys=True and "
          "contains=<these key names>. In your FINAL code do NOT keep this keys=False call (it depends "
          "on rotating VALUES and will break when postings change) — HARDCODE these key names in a "
          "single keys=True call instead." % (len(objs), found), flush=True)
    return found
