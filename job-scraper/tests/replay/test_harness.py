"""The cassette must tell apart requests that differ only in GET params or POST body (pagination)."""
import sys
import json
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

API = "https://jobs.example.com/api"


def _replay_web(record_calls):
    rec = harness.Recorder()
    for method, kwargs, text in record_calls:
        rec.record(method, API, harness.Resp(200, text, API), **kwargs)
    # round-trip through JSON, exactly as cassette.json is written and read
    cassette = harness.Cassette(json.loads(json.dumps(rec.entries)))
    return harness.replay_web_class(cassette)()


def test_get_pages_differing_only_in_params_are_kept_apart():
    web = _replay_web([("GET", {"params": {"page": 1}}, "page-1"),
                       ("GET", {"params": {"page": 2}}, "page-2")])
    assert web.get(API, params={"page": 1}).text == "page-1"
    assert web.get(API, params={"page": 2}).text == "page-2"


def test_post_pages_differing_only_in_body_are_kept_apart():
    web = _replay_web([("POST", {"body": {"offset": 0, "limit": 20}}, "first"),
                       ("POST", {"body": {"offset": 20, "limit": 20}}, "second")])
    assert web.post(API, json={"limit": 20, "offset": 0}).text == "first"
    assert web.post(API, json={"limit": 20, "offset": 20}).text == "second"


def _echo(request):
    return json.dumps(request, sort_keys=True)


class _FakeRealWeb:
    # stands in for sandbox hitweb.Web: echoes the request back as the response text
    def __init__(self, **_):
        pass

    def get(self, url, params=None, **_):
        return harness.Resp(200, "GET " + _echo(params), url)

    def post(self, url, json=None, data=None, **_):
        return harness.Resp(200, "POST " + _echo([json, data]), url)


def test_recording_a_reused_and_mutated_dict_keeps_every_page(monkeypatch):
    monkeypatch.setattr(harness, "_load_module", lambda name, path: type("m", (), {"Web": _FakeRealWeb}))
    rec = harness.Recorder()
    web = harness.recording_web_class(rec)()
    params, body = {"page": 1}, {"offset": 0, "limit": 20}
    sent = []
    for _ in range(3):
        sent.append((dict(params), web.get(API, params=params).text))
        params["page"] += 1
    for _ in range(2):
        sent.append((dict(body), web.post(API, json=body).text))
        body["offset"] += 20

    replay = harness.replay_web_class(harness.Cassette(json.loads(json.dumps(rec.entries))))()
    for request, text in sent[:3]:
        assert replay.get(API, params=request).text == text
    for request, text in sent[3:]:
        assert replay.post(API, json=request).text == text


def test_post_with_both_json_and_data_keys_on_both():
    web = _replay_web([("POST", {"body": {"json": {"q": "x"}, "data": {"page": 1}}}, "p1"),
                       ("POST", {"body": {"json": {"q": "x"}, "data": {"page": 2}}}, "p2")])
    assert web.post(API, json={"q": "x"}, data={"page": 1}).text == "p1"
    assert web.post(API, json={"q": "x"}, data={"page": 2}).text == "p2"


def test_plain_get_still_matches_and_unknown_request_misses():
    web = _replay_web([("GET", {}, "board")])
    assert web.get(API).text == "board"
    with pytest.raises(LookupError):
        web.get(API, params={"page": 2})
