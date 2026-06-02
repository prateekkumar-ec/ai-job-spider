import os
import json as _json
import time

RETRY_STATUS = {429, 500, 502, 503, 504}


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

    def _do(self, method, url, headers=None, params=None, json=None, data=None):
        h = {**self.base_headers, **(headers or {})}
        last = None
        for attempt in range(self.retries):
            try:
                kw = {"timeout": self.timeout, "headers": h, "proxies": _proxies()}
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
                time.sleep(2 ** attempt)
        raise last

    def get(self, url, headers=None, params=None):
        return self._do("GET", url, headers=headers, params=params)

    def post(self, url, json=None, data=None, headers=None):
        return self._do("POST", url, headers=headers, json=json, data=data)
