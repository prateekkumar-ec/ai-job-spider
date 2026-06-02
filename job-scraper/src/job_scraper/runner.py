import os
import json
import threading
import subprocess
import uuid

IMAGE = os.environ.get("SANDBOX_IMAGE", "job-scraper-sandbox:latest")
PAGE = "__JOB_PAGE__"
ERROR = "__JOB_ERROR__"
END = "__JOB_END__"


def _run(args, timeout=None):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def _proxy_env():
    # USE_PROXIES (from .env or the shell) toggles the rotating proxies that hide our IP. Parse it
    # as a real boolean so USE_PROXIES=0/false DISABLES (a bare non-empty string used to enable).
    if os.environ.get("USE_PROXIES", "").strip().lower() not in ("1", "true", "yes", "on"):
        return []
    plist = os.environ.get("PROXIES", "")
    if not plist:
        pf = os.environ.get("PROXIES_FILE", "proxies.txt")
        if os.path.exists(pf):
            with open(pf) as f:
                plist = ",".join(ln.strip() for ln in f if ln.strip())
    return ["-e", "PROXIES=" + plist] if plist else []


def run_scraper(code, allow_hosts, idle_timeout=300, hard_cap=1800, memory="1g",
                cpus="2", on_page=None, max_pages=None):
    rid = uuid.uuid4().hex[:10]
    net = f"cage-{rid}"
    proxy = f"proxy-{rid}"
    run_name = f"run-{rid}"
    allow = ",".join(allow_hosts)
    rows, pages, error, logs = [], 0, None, []
    killed = {"reason": None}
    try:
        _run(["docker", "network", "create", "--internal", net])
        _run([
            "docker", "run", "-d", "--rm", "--name", proxy,
            "--cap-drop=ALL", "--security-opt", "no-new-privileges",
            "--memory=256m", "--pids-limit=128",
            "-e", f"ALLOW={allow}", "-e", "PROXY_PORT=8080",
            *_proxy_env(),  # server-only: rotating upstream proxies to hide our IP
            IMAGE, "python", "/home/runner/proxy.py",
        ])
        _run(["docker", "network", "connect", net, proxy])

        proc = subprocess.Popen([
            "docker", "run", "-i", "--rm", "--name", run_name,
            "--network", net,
            "--cap-drop=ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp", "--tmpfs", "/home/runner/.cache",
            "--shm-size=256m", f"--memory={memory}", f"--cpus={cpus}",
            "--pids-limit=512",
            "-e", f"HTTP_PROXY=http://{proxy}:8080",
            "-e", f"HTTPS_PROXY=http://{proxy}:8080",
            "-e", f"http_proxy=http://{proxy}:8080",
            "-e", f"https_proxy=http://{proxy}:8080",
            IMAGE, "python", "/home/runner/bootstrap.py",
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True)

        def kill(reason):
            if killed["reason"] is None:
                killed["reason"] = reason
            _run(["docker", "kill", run_name], timeout=20)

        hard_timer = threading.Timer(hard_cap, lambda: kill("hard_cap"))
        idle_timer = {"t": threading.Timer(idle_timeout, lambda: kill("idle"))}

        def reset_idle():
            idle_timer["t"].cancel()
            idle_timer["t"] = threading.Timer(idle_timeout, lambda: kill("idle"))
            idle_timer["t"].start()

        hard_timer.start()
        idle_timer["t"].start()
        try:
            proc.stdin.write(code)
            proc.stdin.close()
            for line in proc.stdout:
                if PAGE in line:
                    body = line.split(PAGE, 1)[1].split(END, 1)[0]
                    try:
                        batch = json.loads(body)
                    except Exception:
                        continue
                    rows.extend(batch)
                    pages += 1
                    reset_idle()
                    if on_page and batch:
                        on_page(batch)
                    if max_pages and pages >= max_pages:
                        kill("max_pages")
                        break
                elif ERROR in line:
                    error = line.split(ERROR, 1)[1].split(END, 1)[0].replace("\\n", "\n")
                else:  # anything the code printed (utility.show probes) — debugger feedback
                    s = line.rstrip("\n")
                    if s.strip() and len(logs) < 1000:
                        logs.append(s[:2000])
            proc.wait()
        finally:
            idle_timer["t"].cancel()
            hard_timer.cancel()
    finally:
        _run(["docker", "rm", "-f", proxy], timeout=20)
        _run(["docker", "network", "rm", net], timeout=20)

    reason = killed["reason"]
    ok = error is None and pages > 0
    return {"ok": ok, "rows": rows, "pages": pages, "error": error, "logs": logs,
            "killed": reason, "complete": reason is None or reason == "max_pages"}
