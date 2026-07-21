"""Recon visibility probe — a MANUAL diagnostic (NOT a pytest test: needs network + a browser).

When onboarding a site fails with "no jobs found", run this to see WHY the explorer was blind:

    python tests/diagnostics/recon_probe.py https://site.com/careers

It captures two independent views of the page and prints a verdict:

  1. BROWSER view — loads the URL in headless Chromium exactly like the explorer (compressed,
     scrolls to trigger lazy content), records every request, saves a screenshot + rendered DOM.
  2. HTTP view    — fetches the same URL UNCOMPRESSED via stdlib and scans its first-party JS
     chunks for data-source endpoints. This is what caught the themednet case: a CDN that serves a
     different (broken) build to compressed/browser requests than to plain ones, so the lazy embed
     never fires in the browser even though the data source is right there in the static JS.

It flags known ATS job-board hosts (Ashby/Greenhouse/Lever/...) in EITHER view, so you immediately
learn the real data source even when the page renders nothing.

Env overrides:
  PROBE_PROXY=user:pass@host:port   route the browser through a proxy
  PROBE_UA='Mozilla/5.0 ...'        override the browser User-Agent
  CLICK_TEXT='View Open Positions'  also click an element with this text (triggers lazy embeds)

Writes recon_probe.png + recon_probe.html in the current directory.
"""
import os
import re
import sys
import gzip
import urllib.request
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "https://www.themednet.org/careers"

# known ATS job boards: host substring -> (name, how to read it). The board slug is usually visible
# in the page's static JS even when the client-side embed never renders, so HTTP view can find it.
ATS = [
    ("ashbyhq.com",          "Ashby",          "api.ashbyhq.com/posting-api/job-board/<slug>"),
    ("greenhouse.io",        "Greenhouse",     "boards-api.greenhouse.io/v1/boards/<slug>/jobs"),
    ("grnhse",               "Greenhouse",     "boards-api.greenhouse.io/v1/boards/<slug>/jobs"),
    ("lever.co",             "Lever",          "api.lever.co/v0/postings/<slug>"),
    ("workable.com",         "Workable",       "<slug>.workable.com/api/..."),
    ("myworkdayjobs.com",    "Workday",        "<host>/wday/cxs/.../jobs"),
    ("smartrecruiters.com",  "SmartRecruiters","api.smartrecruiters.com/v1/companies/<slug>/postings"),
    ("recruitee.com",        "Recruitee",      "<slug>.recruitee.com/api/offers"),
    ("jobvite.com",          "Jobvite",        "jobvite board"),
    ("bamboohr.com",         "BambooHR",       "<slug>.bamboohr.com/careers/list"),
]


def ats_hits(text):
    return sorted({name for sub, name, _ in ATS if sub in (text or "")})


def http_view(url):
    # plain stdlib GET (no Accept-Encoding -> server returns uncompressed: dodges CDN cache variants
    # that only break for compressed requests). Then scan first-party JS chunks for ATS board urls.
    host = urlparse(url).hostname or ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "recon-probe/1.0"})
        raw = urllib.request.urlopen(req, timeout=20).read()
        html = (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode("utf-8", "replace")
    except Exception as e:
        print("  http fetch error:", e)
        return
    print(f"  html_bytes     : {len(html)}")
    print(f"  ATS in html    : {ats_hits(html) or '-'}")

    # first-party script urls (relative or same-host); fetch each and look for ATS board urls/slugs.
    srcs = re.findall(r'src="([^"]+\.js[^"]*)"', html)
    chunks, seen = [], set()
    for s in srcs:
        full = urljoin(url, s)
        if (urlparse(full).hostname or "") == host and full not in seen:
            seen.add(full)
            chunks.append(full)
    found = {}
    for c in chunks[:60]:
        try:
            body = urllib.request.urlopen(c, timeout=20).read().decode("utf-8", "replace")
        except Exception:
            continue
        for m in re.findall(r'(?:jobs|boards|api)\.(?:ashbyhq|greenhouse|lever|workable|smartrecruiters'
                            r'|recruitee|jobvite|bamboohr)\.[a-z]+/[A-Za-z0-9_./-]+', body):
            found.setdefault(m, c.rsplit("/", 1)[-1])
    print(f"  JS chunks      : {len(chunks)}")
    if found:
        print("  data source(s) in static JS (works even when the browser embed never fires):")
        for u, ch in sorted(found.items()):
            print(f"     {u}   [{ch}]")
    else:
        print("  data source(s) in static JS : none found")


def browser_view(url):
    reqs = []
    proxy = os.environ.get("PROBE_PROXY", "").strip()
    launch_proxy = None
    if proxy:
        auth, _, hostport = proxy.rpartition("@")
        user, _, pw = auth.partition(":")
        launch_proxy = {"server": "http://" + hostport}
        if auth:
            launch_proxy["username"], launch_proxy["password"] = user, pw
        print("  proxy          :", hostport)
    ua = os.environ.get("PROBE_UA", "").strip()
    click_text = os.environ.get("CLICK_TEXT", "").strip()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=launch_proxy)
        ctx = browser.new_context(user_agent=ua or None)
        page = ctx.new_page()
        page.on("request", lambda r: reqs.append(r.url))
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            print("  goto error:", e)
        page.wait_for_timeout(3000)
        # scroll the whole page to fire IntersectionObserver / lazy embeds, then optional click
        try:
            for _ in range(6):
                page.mouse.wheel(0, 4000)
                page.wait_for_timeout(500)
        except Exception:
            pass
        if click_text:
            try:
                page.get_by_text(click_text, exact=False).first.click(timeout=4000)
            except Exception as e:
                print("  click error:", e)
        page.wait_for_timeout(5000)

        html = page.content()
        page.screenshot(path="recon_probe.png", full_page=True)
        with open("recon_probe.html", "w") as f:
            f.write(html)

        third = sorted({urlparse(u).hostname for u in reqs
                        if (urlparse(u).hostname or "") != (urlparse(url).hostname or "")})
        print(f"  final_url      : {page.url}")
        print(f"  title          : {page.title()}")
        print(f"  total_requests : {len(reqs)}")
        print(f"  ATS in requests: {ats_hits(' '.join(reqs)) or '-'}")
        print(f"  third-party hosts: {third or '-'}")
        browser.close()
    return reqs


def main():
    print(f"\n=== RECON PROBE: {URL} ===")
    print("\n[BROWSER view] (headless, compressed — what the explorer actually sees)")
    reqs = browser_view(URL)
    print("\n[HTTP view] (uncompressed stdlib fetch + static-JS scan)")
    http_view(URL)

    browser_ats = ats_hits(" ".join(reqs))
    print("\n=== VERDICT ===")
    if browser_ats:
        print(f"Browser captured an ATS data source ({', '.join(browser_ats)}) — recon should onboard "
              "this normally.")
    else:
        print("Browser captured NO ATS data source. If the HTTP view above found one in the static JS,"
              " the page is hiding its data source from the browser build (lazy embed / CDN cache "
              "variance) — that is why recon is blind. The board url + slug from the HTTP view IS the "
              "real data source.")
    print("saved recon_probe.png + recon_probe.html\n")


if __name__ == "__main__":
    main()
