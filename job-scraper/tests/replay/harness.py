"""Runs a frozen scraper.py on this machine, without Docker, with `hitweb` swapped out.

A scraper does `from hitweb import Web` and calls `web.get(...)` / `web.post(...)`. This module
decides what `hitweb` means for that run:

  replay  (test_replay.py) -> a fake Web that answers from cassette.json, no network
  record  (record.py)      -> the real sandbox Web, with every response copied into a recorder

`utility` is always the real sandbox/utility.py and the rows always go through the real
normalize(), so a change to either shows up as a diff against snapshot.json.
"""
import ast
import sys
import types
import json
import importlib.util
from pathlib import Path

from job_scraper.normalize import normalize

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]                 # .../job-scraper
_SANDBOX = _ROOT / "sandbox"


# --- sites -------------------------------------------------------------------------------------

def sites_dir():
    return _HERE / "sites"


def sites_with_cassette():
    # only recorded sites (cassette + snapshot present) can be replayed
    d = sites_dir()
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir()
                  if p.is_dir() and (p / "cassette.json").exists() and (p / "snapshot.json").exists())


# --- request identity: method + url + GET params + POST body -----------------------------------

def _frozen(value):
    # a JSON copy: the cassette must hold the request as sent, even if the scraper later mutates it
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return json.loads(json.dumps(value, default=str)) if value not in ("", None) else None


def _body(json_body=None, data=None):
    # transports differ on which wins when both are given, so the key keeps both
    if json_body is not None and data is not None:
        return _frozen({"json": json_body, "data": data})
    return _frozen(json_body if json_body is not None else data)


def request_key(method, url, params=None, body=None):
    # params and body are part of the key so page 2 of a paginated API never overwrites page 1
    return json.dumps([method.upper(), url, _frozen(params or None), body], sort_keys=True, default=str)


# --- the response object the scraper sees (same shape as sandbox/hitweb.Resp) -------------------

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


# --- replay: a fake Web that answers from the cassette -----------------------------------------

class Cassette:
    def __init__(self, entries):
        self._by_key = {request_key(e["method"], e["url"], e.get("params"), e.get("body")): e
                        for e in entries}

    def respond(self, method, url, params=None, body=None):
        e = self._by_key.get(request_key(method, url, params, body))
        if e is None:
            raise LookupError(
                f"replay miss: {method} {url} params={params!r} body={body!r} is not in the cassette. "
                "Re-record this site (tests/replay/record.py) if its requests changed.")
        return Resp(e.get("status", 200), e.get("text", ""), url)


def load_cassette(path):
    return Cassette(json.loads(Path(path).read_text()))


def replay_web_class(cassette):
    class ReplayWeb:
        def __init__(self, impersonate=None, headers=None, timeout=30, retries=4):
            pass

        def get(self, url, headers=None, params=None, http_version=None, **_):
            return cassette.respond("GET", url, params=params)

        def post(self, url, json=None, data=None, headers=None, http_version=None, **_):
            return cassette.respond("POST", url, body=_body(json, data))

    return ReplayWeb


# --- record: the real Web, with every response copied into a recorder --------------------------

class Recorder:
    def __init__(self):
        self.entries = []

    def record(self, method, url, resp, params=None, body=None):
        entry = {"method": method.upper(), "url": url}
        if params:
            entry["params"] = _frozen(params)
        if body is not None:
            entry["body"] = _frozen(body)
        entry.update(status=resp.status, text=resp.text)
        self.entries.append(entry)


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def recording_web_class(recorder):
    real = _load_module("hitweb_real", _SANDBOX / "hitweb.py")

    class RecordingWeb:
        def __init__(self, impersonate=None, headers=None, timeout=30, retries=4):
            self._w = real.Web(impersonate=impersonate, headers=headers, timeout=timeout, retries=retries)

        def get(self, url, headers=None, params=None, http_version=None, **_):
            r = self._w.get(url, headers=headers, params=params, http_version=http_version)
            recorder.record("GET", url, r, params=params)
            return r

        def post(self, url, json=None, data=None, headers=None, http_version=None, **_):
            r = self._w.post(url, json=json, data=data, headers=headers, http_version=http_version)
            recorder.record("POST", url, r, body=_body(json, data))
            return r

    return RecordingWeb


# --- run: execute scrape() with hitweb swapped (same contract as sandbox/bootstrap.py) ---------

def _strip_self_drive(src):
    # drop top-level statements that call scrape(), as the sandbox does, so it runs exactly once
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return src
    tree.body = [n for n in tree.body
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                 or not any(isinstance(x, ast.Name) and x.id == "scrape" for x in ast.walk(n))]
    return ast.fix_missing_locations(tree)


def run_scraper_offline(code, web_cls):
    """Run the scraper with `hitweb.Web` = web_cls and the real utility; return every row it yielded."""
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


# --- normalize: the production normalizer, then the readable snapshot view ---------------------

def normalize_rows(rows, meta):
    out, _dropped = normalize(rows, meta.get("cpc_id", "replay"), meta.get("seed_url"))
    return out


def as_golden(jobs):
    # `raw` is the verbatim row: bulky, and the canonical fields already cover it
    return [{k: v for k, v in j.items() if k != "raw"} for j in jobs]
