"""
Proxy egress test — proves the rotating proxies hide our IP, exercised through the
EXACT path the executor uses: run_scraper() -> Docker cage -> proxy.py -> hitweb.
It does NOT test proxies with `requests` directly; it runs a tiny scraper just like
a real artifact, toggling USE_PROXIES the way production reads it.

Run from job-scraper/ (needs Docker + the job-scraper-sandbox image + proxies.txt):
    python tests/test_proxy.py
    python tests/test_proxy.py --rounds 5      # more proxied fetches to show rotation

Note: the proxies whitelist the SERVER's IP, so the proxied half only succeeds on the
server. On a non-whitelisted machine the proxied fetch will fail (proxy refuses) — that
itself confirms the request really left via the proxy, not direct.
"""
import os
import sys
import argparse

from job_scraper.runner import run_scraper

IP_HOST = "api.ipify.org"
# a minimal artifact-shaped scraper: fetch our apparent IP through hitweb, yield it.
SCRAPER = '''
from hitweb import Web
def scrape():
    yield [Web().get("https://api.ipify.org?format=json").json()]
'''


def egress_ip(use_proxies):
    # set the flag exactly where _proxy_env() reads it, then run the cage like the executor does
    os.environ["USE_PROXIES"] = "1" if use_proxies else "0"
    res = run_scraper(SCRAPER, [IP_HOST], max_pages=1)
    if not (res["ok"] and res["rows"]):
        return None, res
    return res["rows"][0].get("ip"), res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=3, help="proxied fetches (to show rotation)")
    args = ap.parse_args()

    print("== proxy test (via the executor's run_scraper -> cage -> hitweb path) ==\n")

    direct, res = egress_ip(use_proxies=False)
    if not direct:
        print(f"[FAIL] direct run never returned an IP — error={res['error']!r} logs={res.get('logs')}")
        return 2
    print(f"direct  (USE_PROXIES=0): {direct}   <- our real egress IP")

    proxied = []
    for i in range(args.rounds):
        ip, res = egress_ip(use_proxies=True)
        if not ip:
            print(f"[FAIL] proxied run {i+1} failed — error={res['error']!r} logs={res.get('logs')}")
            print("       (on a non-whitelisted host this is expected — proxy refused the CONNECT)")
            return 2
        proxied.append(ip)
    print(f"proxied (USE_PROXIES=1): {proxied}")

    hidden = all(ip != direct for ip in proxied)
    rotated = len(set(proxied)) > 1
    print()
    print(f"IP hidden  (every proxied IP != direct): {'YES ✓' if hidden else 'NO ✗ — proxy NOT engaged'}")
    print(f"rotating   (proxied IPs vary)          : {'yes' if rotated else 'no (same proxy drawn each time)'}")
    print("\nRESULT:", "PASS ✓ — egress goes through the proxies, server IP hidden"
          if hidden else "FAIL ✗ — proxied IP matches our real IP")
    return 0 if hidden else 1


if __name__ == "__main__":
    sys.exit(main())
