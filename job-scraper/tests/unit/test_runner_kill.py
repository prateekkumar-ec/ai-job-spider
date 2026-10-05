"""runner.run_scraper must return once it stops reading, even if the docker client never exits."""
import subprocess
import sys
import threading

from job_scraper import runner

# Two pages, then far more output than a pipe buffer holds, then hang: the client stays alive,
# blocked writing to stdout, exactly like a docker client whose container is already gone.
FLOOD = """
import json, sys, time
sys.stdin.read()
for i in range(2):
    print("__JOB_PAGE__" + json.dumps([{"n": i}]) + "__JOB_END__", flush=True)
sys.stdout.write("x" * (1 << 20) + "\\n"); sys.stdout.flush()
time.sleep(120)
"""

# No output at all, never exits: only a timer can end the run.
SILENT = "import sys, time\nsys.stdin.read()\ntime.sleep(120)\n"


def _run_with_fake_client(monkeypatch, child, **kwargs):
    real_popen = subprocess.Popen
    spawned = []

    def fake_popen(args, **kw):
        p = real_popen([sys.executable, "-c", child], **kw)
        spawned.append(p)
        return p

    monkeypatch.setattr(runner, "_run", lambda *a, **k: None)  # no docker
    monkeypatch.setattr(runner.subprocess, "Popen", fake_popen)

    out = {}
    t = threading.Thread(target=lambda: out.update(res=runner.run_scraper("code", ["x"], **kwargs)),
                         daemon=True)
    t.start()
    t.join(timeout=10)
    hung = t.is_alive()
    for p in spawned:
        p.kill()
    t.join(timeout=5)
    return hung, out.get("res")


def test_max_pages_does_not_wait_on_blocked_client(monkeypatch):
    hung, res = _run_with_fake_client(monkeypatch, FLOOD, max_pages=2,
                                      idle_timeout=60, hard_cap=60)
    assert not hung
    assert res["pages"] == 2
    assert res["killed"] == "max_pages"
    assert res["ok"] and res["complete"]


def test_idle_timer_ends_run_when_client_hangs(monkeypatch):
    hung, res = _run_with_fake_client(monkeypatch, SILENT, idle_timeout=1, hard_cap=60)
    assert not hung
    assert res["killed"] == "idle"
    assert not res["complete"]
