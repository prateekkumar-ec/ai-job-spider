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


def cmd_onboard(args):
    from job_scraper.generate.recon import recon
    from job_scraper.generate.explorer import explore
    from job_scraper.generate.generator import generate
    from job_scraper import store
    site = urlparse(args.url).hostname
    discover = recon if args.dumb else explore
    print(f"[{discover.__name__}] {args.url}")
    rc = discover(args.url)
    pages = len((rc.get("listing") or {}).get("pages", []))
    print(f"[discover] {pages} listing page(s) captured; "
          f"plan={'yes' if rc.get('plan') else 'n/a'}")
    store.save_explorer_input(site, rc, args.url)  # persist NOW — never lose a good explore
    print(f"[store] explorer_input saved; if generate fails, run `ok regen {site}` to retry")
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
    store.save_artifact(site, gen["code"], gen["allow_hosts"], args.url, gen["notes"],
                        explorer_input=rc, status=status, error=err, tokens=tokens, sample=sample)
    print(f"[tokens] explore={tokens['explore'].get('total', 0)} "
          f"generate={tokens['generate'].get('total', 0)} total={tokens['total']}")
    if not ok:
        print(f"[store] saved FAILED artifact for {site} (status=failed, won't run) "
              f"— code + explorer_input + error kept for debugging")
        print(json.dumps(gen.get("verify") or {}, indent=2)[:4000])
        sys.exit(1)
    v = gen["verify"]
    print(f"[store] saved active artifact for {site} "
          f"(pagination verified: {len(v['rows'])} rows across {v['pages']} pages; "
          f"full crawl runs in production)")


def cmd_regen(args):
    from job_scraper.generate.generator import generate
    from job_scraper import store
    art = store.db().artifacts.find_one({"_id": args.site})
    if not art or not art.get("explorer_input"):
        print("no stored explorer_input for", args.site)
        sys.exit(1)
    rc = art["explorer_input"]
    print(f"[regen] reusing stored explorer_input for {args.site}, running generate")
    gen = generate(rc)
    ok = bool(gen.get("ok") and gen.get("code"))
    status = "active" if ok else "failed"
    tokens = _tokens(rc, gen)
    v = gen.get("verify") or {}
    err = None if ok else json.dumps({"notes": gen.get("notes"), "error": v.get("error"),
                                      "pages": v.get("pages"),
                                      "row_count": len(v.get("rows") or [])}, default=str)
    sample = (v.get("rows") or [None])[0]
    store.save_artifact(args.site, gen["code"], gen["allow_hosts"], art.get("seed_url"),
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
    art = store.db().artifacts.find_one({"_id": args.site})
    if not art:
        print("no artifact")
        sys.exit(1)
    print(run_once(art))


def cmd_exec(args):
    from job_scraper.execute.executor import loop
    loop(interval=args.interval)


def main():
    p = argparse.ArgumentParser(prog="job-scraper")
    sub = p.add_subparsers(required=True)
    r = sub.add_parser("recon"); r.add_argument("url"); r.set_defaults(fn=cmd_recon)
    x = sub.add_parser("explore"); x.add_argument("url"); x.set_defaults(fn=cmd_explore)
    o = sub.add_parser("onboard"); o.add_argument("url")
    o.add_argument("--dumb", action="store_true"); o.set_defaults(fn=cmd_onboard)
    rg = sub.add_parser("regen"); rg.add_argument("site"); rg.set_defaults(fn=cmd_regen)
    ru = sub.add_parser("run"); ru.add_argument("site"); ru.set_defaults(fn=cmd_run)
    e = sub.add_parser("exec"); e.add_argument("--interval", type=int, default=900)
    e.set_defaults(fn=cmd_exec)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
