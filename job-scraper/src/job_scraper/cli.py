import sys
import json
import argparse
from urllib.parse import urlparse
from dotenv import load_dotenv

load_dotenv()


def _tokens(rc, gen):
    ex = (rc or {}).get("usage") or {}
    ge = (gen or {}).get("usage") or {}
    return {"explore": ex, "generate": ge,
            "total": ex.get("total", 0) + ge.get("total", 0)}


def cmd_recon(args):
    from job_scraper.generate.recon import recon
    print(json.dumps(recon(args.url), indent=2)[:20000])


def cmd_explore(args):
    from job_scraper.generate.explorer import explore
    rc = explore(args.url)
    listing = rc.get("listing") or {}
    detail = rc.get("detail") or {}
    out = {
        "plan": rc.get("plan"),
        "listing": {
            "data_source": listing.get("data_source"),
            "page_size": listing.get("page_size"), "total_hint": listing.get("total_hint"),
            "items_selector": listing.get("items_selector"),
            "pages": [{"page_url": p.get("page_url"),
                       "calls": [n.get("url") for n in p.get("network_calls", [])]}
                      for p in listing.get("pages", [])],
        },
        "detail": {
            "data_source": detail.get("data_source"),
            "samples": [{"url": s.get("page_url"), "json_ld": len(s.get("json_ld") or [])}
                        for s in detail.get("samples", [])],
        },
        "nav_path": rc.get("nav_path"),
    }
    print(json.dumps(out, indent=2, default=str)[:20000])


def _onboard(url, dumb=False):
    # one site, end to end. Returns a result dict and NEVER calls sys.exit, so batch() can keep
    # going. explorer_input is saved before generate, so a generate failure is regen-able.
    from job_scraper.generate.recon import recon
    from job_scraper.generate.explorer import explore
    from job_scraper.generate.generator import generate
    from job_scraper import store
    site = urlparse(url).hostname
    discover = recon if dumb else explore
    print(f"[{discover.__name__}] {url}")
    rc = discover(url)
    if rc.get("blocked"):  # explorer bailed (bot-wall / inaccessible) — no point generating
        store.save_explorer_input(url, rc)
        tk = (rc.get("usage") or {}).get("total", 0)
        print(f"[discover] BLOCKED — {rc['blocked']}; skipping generate (explore tokens={tk})")
        print(f"[store] explorer_input saved; re-explore later with `job-scraper onboard {url}`")
        return {"site": site, "ok": False, "rows": 0, "pages": None,
                "total_tokens": tk, "blocked": rc["blocked"]}
    pages = len((rc.get("listing") or {}).get("pages", []))
    print(f"[discover] {pages} listing page(s) captured; "
          f"plan={'yes' if rc.get('plan') else 'n/a'}")
    store.save_explorer_input(url, rc)  # persist NOW — never lose a good explore (keyed by seed url)
    print(f"[store] explorer_input saved; if generate fails, run `job-scraper regen {site}` to retry")
    print("[generate] starting agent loop")
    gen = generate(rc)
    ok = bool(gen.get("ok") and gen.get("code"))
    status = "active" if ok else "failed"
    tokens = _tokens(rc, gen)
    v = gen.get("verify") or {}
    err = None if ok else json.dumps({"notes": gen.get("notes"), "error": v.get("error"),
                                      "pages": v.get("pages"),
                                      "row_count": len(v.get("rows") or [])}, default=str)
    sample = (v.get("rows") or [None])[0]
    store.save_artifact(url, gen["code"], gen["allow_hosts"], gen["notes"],
                        explorer_input=rc, status=status, error=err, tokens=tokens, sample=sample)
    rows, pg = len(v.get("rows") or []), v.get("pages")
    print(f"[tokens] explore={tokens['explore'].get('total', 0)} "
          f"generate={tokens['generate'].get('total', 0)} total={tokens['total']}")
    if ok:
        print(f"[store] saved ACTIVE artifact for {site} ({rows} rows across {pg} pages)")
    else:
        print(f"[store] saved FAILED artifact for {site} — code + explorer_input + error kept "
              f"(debug: job-scraper regen {site})")
    return {"site": site, "ok": ok, "rows": rows, "pages": pg,
            "total_tokens": tokens["total"]}


def cmd_onboard(args):
    res = _onboard(args.url, dumb=args.dumb)
    if not res["ok"]:
        sys.exit(1)


def _read_urls(path):
    with open(path) as f:
        return [s.strip() for s in f if s.strip() and not s.strip().startswith("#")]


def cmd_batch(args):
    from job_scraper import store
    urls = _read_urls(args.file)
    print(f"[batch] {len(urls)} url(s) from {args.file}"
          f"{' (skipping already-active)' if args.skip_existing else ''}")
    results = []
    for i, url in enumerate(urls, 1):
        site = urlparse(url).hostname
        if args.skip_existing:
            art = store.find_artifact(url)
            if art and art.get("status") == "active":
                print(f"\n=== [{i}/{len(urls)}] {url} — SKIP (already active) ===")
                results.append({"site": site, "ok": True, "skipped": True})
                continue
        print(f"\n=========== [{i}/{len(urls)}] {url} ===========")
        try:
            results.append(_onboard(url, dumb=args.dumb))
        except KeyboardInterrupt:
            print("\n[batch] interrupted — stopping early")
            break
        except Exception as e:  # one site's crash must not abort the batch
            import traceback
            traceback.print_exc()
            print(f"[batch] {site} crashed: {e}")
            results.append({"site": site, "ok": False, "error": str(e)[:200]})

    active = [r for r in results if r.get("ok") and not r.get("skipped")]
    skipped = [r for r in results if r.get("skipped")]
    failed = [r for r in results if not r.get("ok")]
    tok = sum(r.get("total_tokens") or 0 for r in results)
    print("\n================ BATCH SUMMARY ================")
    print(f" total={len(urls)}  active={len(active)}  failed={len(failed)}  skipped={len(skipped)}"
          f"  tokens={tok}")
    for r in failed:
        print(f"   ✗ {r['site']}  ({r.get('error') or 'generate failed'})"
              f"   → retry: job-scraper regen {r['site']}")
    sys.exit(1 if failed else 0)


def cmd_regen(args):
    from job_scraper.generate.generator import generate
    from job_scraper import store
    art = store.find_artifact(args.seed)
    if not art or not art.get("explorer_input"):
        print("no stored explorer_input for", args.seed)
        sys.exit(1)
    rc = art["explorer_input"]
    if rc.get("blocked"):  # stored explore was a bot-wall bail — regen can't help, re-explore needed
        print(f"[regen] stored explore is BLOCKED ({rc['blocked']}) — nothing to generate from. "
              f"Re-run `job-scraper onboard {art.get('seed_url')}` to explore again.")
        sys.exit(1)
    print(f"[regen] reusing stored explorer_input for {art.get('seed_url')}, running generate")
    gen = generate(rc)
    ok = bool(gen.get("ok") and gen.get("code"))
    status = "active" if ok else "failed"
    tokens = _tokens(rc, gen)
    v = gen.get("verify") or {}
    err = None if ok else json.dumps({"notes": gen.get("notes"), "error": v.get("error"),
                                      "pages": v.get("pages"),
                                      "row_count": len(v.get("rows") or [])}, default=str)
    sample = (v.get("rows") or [None])[0]
    store.save_artifact(art["seed_url"], gen["code"], gen["allow_hosts"],
                        gen["notes"], explorer_input=rc, status=status, error=err,
                        tokens=tokens, sample=sample)
    print(f"[tokens] generate={tokens['generate'].get('total', 0)} "
          f"(explore reused={tokens['explore'].get('total', 0)})")
    if not ok:
        print("[regen] FAILED")
        print(json.dumps(gen.get("verify") or {}, indent=2)[:3000])
        sys.exit(1)
    v = gen["verify"]
    print(f"[regen] saved active ({len(v['rows'])} rows across {v['pages']} pages)")


def cmd_run(args):
    from job_scraper import store
    from job_scraper.execute.executor import run_once
    art = store.find_artifact(args.seed)
    if not art:
        print("no artifact")
        sys.exit(1)
    print(run_once(art))


def cmd_exec(args):
    from job_scraper.execute.executor import loop
    loop(interval=args.interval, heal_broken=args.heal, workers=args.workers)


def main():
    p = argparse.ArgumentParser(prog="job-scraper")
    sub = p.add_subparsers(required=True)
    r = sub.add_parser("recon"); r.add_argument("url"); r.set_defaults(fn=cmd_recon)
    x = sub.add_parser("explore"); x.add_argument("url"); x.set_defaults(fn=cmd_explore)
    o = sub.add_parser("onboard"); o.add_argument("url")
    o.add_argument("--dumb", action="store_true"); o.set_defaults(fn=cmd_onboard)
    b = sub.add_parser("batch", help="onboard many URLs from a file (one per line, # comments)")
    b.add_argument("file")
    b.add_argument("--dumb", action="store_true")
    b.add_argument("--skip-existing", action="store_true",
                   help="skip sites that already have an active artifact (resumable)")
    b.set_defaults(fn=cmd_batch)
    rg = sub.add_parser("regen")
    rg.add_argument("seed", help="seed url (the unique key) or a hostname (newest for that host)")
    rg.set_defaults(fn=cmd_regen)
    ru = sub.add_parser("run")
    ru.add_argument("seed", help="seed url (the unique key) or a hostname (newest for that host)")
    ru.set_defaults(fn=cmd_run)
    e = sub.add_parser("exec"); e.add_argument("--interval", type=int, default=900)
    e.add_argument("--workers", type=int, default=None,
                   help="concurrent scrapers per cycle (default EXEC_WORKERS or 4). Each spawns a "
                        "2-CPU container, so ~2*workers cores of load; use 1 for sequential.")
    e.add_argument("--heal", action="store_true",
                   help="also re-generate broken artifacts (uses AI); OFF by default")
    e.set_defaults(fn=cmd_exec)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
