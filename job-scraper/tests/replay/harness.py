"""Offline replay harness for regression-proofing already-working sites.

The idea: for each site we freeze three things in sites/<name>/ —
  scraper.py   the exact working scraper code (the artifact `code`, frozen),
  cassette.json the network responses it received, recorded ONCE from the live site,
  snapshot.json the normalized jobs that code produced from that cassette (the golden).

A replay run re-executes the FROZEN scraper against the FROZEN cassette — no network — through
the REAL sandbox/utility.py and src/job_scraper/normalize.py. Because the input never changes, the
output is fully deterministic: any diff against snapshot.json means a shared-code change (utility's
js_objects, normalize's rules, the hitweb contract) silently altered a site that already worked.
That is exactly the regression we want a red test for.

record.py creates the cassette + snapshot (online, once). This module is the shared machinery used
by both record.py (record mode) and test_replay.py (replay mode).
"""
import ast
import sys
import types
import json
import importlib.util
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]                 # repo root (.../job-scraper)
_SANDBOX = _ROOT / "sandbox"


def sites_dir():
    return _HERE / "sites"


def sites_with_cassette():
    # the sites the replay test can actually run: those that have been recorded. A site that is
    # scaffolded but not yet recorded (no cassette) is skipped, not failed.
    d = sites_dir()
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir()
                  if p.is_dir() and (p / "cassette.json").exists() and (p / "snapshot.json").exists())


# --- the response object the generated code sees (mirrors sandbox/hitweb.Resp) ---
class Resp:
    def __init__(self, status, text, url):
        self.status = status
        self.text = text
        self.url = url

    @property
    def ok(self):
        return 200 <= self.status < 400

    def json(self):
        return json.loads(self.text)


# --- cassette: recorded (method, url) -> response, served back during replay ---
class Cassette:
    def __init__(self, entries):
        # last write wins if a url was fetched twice; the scraper is deterministic so that's fine.
        self._by_key = {(e["method"].upper(), e["url"]): e for e in entries}

    def respond(self, method, url):
        e = self._by_key.get((method.upper(), url))
        if e is None:
            raise LookupError(
                f"replay miss: {method} {url} is not in the cassette. The frozen scraper asked for a "
                "url that was not recorded — re-record this site (tests/replay/record.py) if its "
                "request shape changed, or the code under test is fetching something new.")
        return Resp(e.get("status", 200), e.get("text", ""), url)


def load_cassette(path):
    return Cassette(json.loads(Path(path).read_text()))


def replay_web_class(cassette):
    # a drop-in for hitweb.Web that serves the cassette instead of the network. Signature matches
    # hitweb.Web so the generated code (web = Web(); web.get(...); web.post(...)) runs unchanged.
    class ReplayWeb:
        def __init__(self, impersonate=None, headers=None, timeout=30, retries=4):
            pass

        def get(self, url, headers=None, params=None, http_version=None, **_):
            return cassette.respond("GET", url)

        def post(self, url, json=None, data=None, headers=None, http_version=None, **_):
            return cassette.respond("POST", url)

    return ReplayWeb


# --- recording: wrap the REAL hitweb.Web, capture every response (record mode only) ---
class Recorder:
    def __init__(self):
        self.entries = []

    def record(self, method, url, resp):
        self.entries.append({"method": method.upper(), "url": url,
                             "status": resp.status, "text": resp.text})


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def recording_web_class(recorder):
    # used by record.py ONLY (needs the network). Delegates to the real sandbox Web and tees every
    # response into the recorder so a cassette can be written.
    real = _load_module("hitweb_real", _SANDBOX / "hitweb.py")

    class RecordingWeb:
        def __init__(self, impersonate=None, headers=None, timeout=30, retries=4):
            self._w = real.Web(impersonate=impersonate, headers=headers, timeout=timeout, retries=retries)

        def get(self, url, headers=None, params=None, http_version=None, **_):
            r = self._w.get(url, headers=headers, params=params, http_version=http_version)
            recorder.record("GET", url, r)
            return r

        def post(self, url, json=None, data=None, headers=None, http_version=None, **_):
            r = self._w.post(url, json=json, data=data, headers=headers, http_version=http_version)
            recorder.record("POST", url, r)
            return r

    return RecordingWeb


# --- executing the frozen scraper (mirrors sandbox/bootstrap.py's contract) ---
def _strip_self_drive(src):
    # same guard the cage uses: drop any top-level statement that drives scrape() so importing the
    # module doesn't run the generator; we call scrape() exactly once below.
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return src
    tree.body = [n for n in tree.body
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                 or not any(isinstance(x, ast.Name) and x.id == "scrape" for x in ast.walk(n))]
    return ast.fix_missing_locations(tree)


def run_scraper_offline(code, web_cls):
    # exec the frozen scraper with `hitweb` and `utility` resolved to OUR objects: hitweb.Web is the
    # given web class (replay or recording), utility is the REAL sandbox/utility.py (so changes to it
    # are exercised). Returns the flat list of record dicts scrape() yielded (mirrors bootstrap).
    utility = _load_module("utility", _SANDBOX / "utility.py")
    hitweb_mod = types.ModuleType("hitweb")
    hitweb_mod.Web = web_cls
    hitweb_mod.Resp = Resp

    saved = {k: sys.modules.get(k) for k in ("hitweb", "utility")}
    sys.modules["hitweb"] = hitweb_mod
    sys.modules["utility"] = utility
    try:
        ns = {}
        exec(compile(_strip_self_drive(code), "scraper", "exec"), ns)
        if "scrape" not in ns:
            raise RuntimeError("no scrape() defined")
        result = ns["scrape"]()
        if isinstance(result, (list, dict)):
            result = [result]
        rows = []
        if result is not None:
            for batch in result:
                if isinstance(batch, dict):
                    batch = [batch]
                rows.extend(batch)
        return rows
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def normalize_rows(rows, meta):
    # run the scraped rows through the production normalizer, so the snapshot also pins normalize's
    # behaviour (storage gate, url synthesis, sanitization).
    from job_scraper.normalize import normalize
    out, _dropped = normalize(rows, meta.get("cpc_id", "replay"), meta.get("seed_url"))
    return out


def as_golden(jobs):
    # the comparable view: drop `raw` (the verbatim row — bulky and already implied by the rest) so
    # the snapshot stays readable and diffs point at the canonical fields that regressed.
    return [{k: v for k, v in j.items() if k != "raw"} for j in jobs]
