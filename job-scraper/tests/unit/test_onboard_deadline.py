"""onboard_worker._run_with_deadline must kill a site's whole process group once it overruns."""
import os
import sys
import time

from job_scraper import onboard_worker

# Starts a grandchild that ignores SIGTERM (like a wedged browser), records its pid, then hangs.
HANG = """
import subprocess, sys, time
g = subprocess.Popen([sys.executable, "-c",
                      "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"])
open(sys.argv[1], "w").write(str(g.pid))
time.sleep(120)
"""


def _gone(pid, within=5):
    end = time.time() + within
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def test_overrun_kills_the_whole_group(tmp_path):
    pidfile = tmp_path / "grandchild"
    start = time.time()
    rc = onboard_worker._run_with_deadline([sys.executable, "-c", HANG, str(pidfile)],
                                           timeout=2, grace=1)
    assert rc is None
    assert time.time() - start < 10
    assert _gone(int(pidfile.read_text()))


def test_finished_site_returns_its_exit_code():
    rc = onboard_worker._run_with_deadline([sys.executable, "-c", "raise SystemExit(3)"], timeout=10)
    assert rc == 3
