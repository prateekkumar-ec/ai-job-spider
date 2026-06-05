import os
import json as _json
import time
from urllib.parse import quote

RETRY_STATUS = {429, 500, 502, 503, 504}


def _hv(version):
    # translate an http_version like "1.1"/"2" into the curl_cffi kwarg (it wants a CurlHttpVersion
    # enum, not a string). Used both for an explicit caller request and the HTTP/2 error fallback.
    # Best-effort across curl_cffi versions; empty dict if unavailable / not applicable.
    if not version:
        return {}
    try:
        from curl_cffi import CurlHttpVersion
    except Exception:
        try:
            from curl_cffi.const import CurlHttpVersion
        except Exception:
            return {}
    s = str(version)
    if s.startswith("1"):
        return {"http_version": CurlHttpVersion.V1_1}
    if s.startswith("2"):
        return {"http_version": CurlHttpVersion.V2_0}
    return {}


def _ascii_safe(v):
    # HTTP header values MUST be latin-1; a captured header (e.g. a referer carrying localized
    # query params like "...Energiatermelő Kft.") can hold raw non-latin-1 chars that make
    # curl_cffi/requests raise UnicodeEncodeError before the request is even sent. Percent-encode
    # just the offending chars browser-style (ő -> %C5%91), keeping URL/structural punctuation, so
    # the request goes out instead of crashing. Clean values pass through untouched.
    v = str(v)
    try:
        v.encode("latin-1")
        return v
    except UnicodeEncodeError:
        return quote(v, safe="!#$%&'()*+,-./:;=?@[]_~")


def _proxies():
    p = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    return {"http": p, "https": p} if p else None


class Resp:
    def __init__(self, status, text, url):
        self.status = status
        self.text = text
        self.url = url

    @property
    def ok(self):
        return 200 <= self.status < 400

    def json(self):
        return _json.loads(self.text)


class Web:
    def __init__(self, impersonate=None, headers=None, timeout=30, retries=4):
        self.timeout = timeout
        self.retries = retries
        self.base_headers = headers or {}
        self.impersonate = impersonate
        if impersonate:
            from curl_cffi import requests as _curl
            self.sess = _curl.Session(impersonate=impersonate)
        else:
            import requests
            self.sess = requests.Session()
        try:
            self.sess.trust_env = True
        except Exception:
            pass

    def _do(self, method, url, headers=None, params=None, json=None, data=None, http_version=None):
        h = {k: _ascii_safe(v) for k, v in {**self.base_headers, **(headers or {})}.items()}
        last = None
        # honor an explicit http_version (curl_cffi only); h2 errors below can also force h1.
        extra = _hv(http_version) if self.impersonate else {}
        for attempt in range(self.retries):
            try:
                kw = {"timeout": self.timeout, "headers": h, "proxies": _proxies(), **extra}
                if params is not None:
                    kw["params"] = params
                if json is not None:
                    kw["json"] = json
                if data is not None:
                    kw["data"] = data
                r = self.sess.request(method, url, **kw)
                if r.status_code in RETRY_STATUS:
                    raise RuntimeError(f"retryable status {r.status_code}")
                return Resp(r.status_code, r.text, str(r.url))
            except Exception as e:
                last = e
                msg = str(e)
                # eon's CDN (and others) sometimes don't close the HTTP/2 stream cleanly under
                # curl_cffi -> CurlError 92/PROTOCOL_ERROR. Persistent for that host, so retrying
                # on h2 is futile; force HTTP/1.1 for the remaining attempts.
                if self.impersonate and not extra and (
                        "PROTOCOL_ERROR" in msg or "HTTP/2" in msg or "(92)" in msg or "(16)" in msg):
                    extra = _hv("1.1")
                time.sleep(2 ** attempt)
        raise last

    # **_ swallows any stray kwargs the generated code improvises (so it never TypeErrors); only
    # http_version is actually honored.
    def get(self, url, headers=None, params=None, http_version=None, **_):
        return self._do("GET", url, headers=headers, params=params, http_version=http_version)

    def post(self, url, json=None, data=None, headers=None, http_version=None, **_):
        return self._do("POST", url, headers=headers, json=json, data=data, http_version=http_version)
