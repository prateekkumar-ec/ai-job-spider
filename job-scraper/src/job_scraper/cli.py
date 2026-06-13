import sys
import json
import uuid
import textwrap
import argparse
from urllib.parse import urlparse

from job_scraper import config  # noqa: F401  -- importing config loads .env once for the whole app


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


def _onboard(url, dumb=False, cpc_id=None):
    # one site, end to end, identified by cpc_id (the unique key). Returns a result dict and NEVER
    # calls sys.exit, so batch() can keep going. explorer_input is saved before generate, so a
    # generate failure is regen-able. CLI/manual onboards with no cpc_id get a generated one.
    from job_scraper.generate.recon import recon
    from job_scraper.generate.explorer import explore
    from job_scraper.generate.generator import generate
    from job_scraper import store
    cpc_id = cpc_id or f"manual_{uuid.uuid4()}"  # manual onboards generate their own id
    site = urlparse(url).hostname
    discover = recon if dumb else explore
    print(f"[onboard] cpc_id={cpc_id} | {url}")
    print(f"[{discover.__name__}] {url}")
    rc = discover(url)
    if rc.get("blocked"):  # explorer bailed (bot-wall / inaccessible) — no point generating
        store.save_explorer_input(cpc_id, url, rc)
        store.mark_onboard_failed(cpc_id, f"explore blocked: {rc['blocked']}")  # don't leave 'active'
        tk = (rc.get("usage") or {}).get("total", 0)
        print(f"[discover] BLOCKED — {rc['blocked']}; skipping generate (explore tokens={tk})")
        print(f"[store] artifact marked failed; re-explore later with `job-scraper onboard {url}`")
        return {"cpc_id": cpc_id, "site": site, "ok": False, "rows": 0, "pages": None,
                "total_tokens": tk, "blocked": rc["blocked"]}
    pages = len((rc.get("listing") or {}).get("pages", []))
    print(f"[discover] {pages} listing page(s) captured; "
          f"plan={'yes' if rc.get('plan') else 'n/a'}")
    store.save_explorer_input(cpc_id, url, rc)  # persist NOW — never lose a good explore
    print(f"[store] explorer_input saved; if generate fails, run `job-scraper regen {cpc_id}` to retry")
    print("[generate] starting agent loop")
    try:
        gen = generate(rc)
    except Exception as e:  # a crash (context overflow, API error…) must still record a FAILED
        import traceback     # artifact — otherwise the doc keeps the previous run's stale 'active'
        traceback.print_exc()
        gen = {"ok": False, "code": "", "allow_hosts": [],
               "notes": f"generate crashed: {type(e).__name__}: {e}", "verify": {}, "usage": {}}
    ok = bool(gen.get("ok") and gen.get("code"))
    status = "active" if ok else "failed"
    tokens = _tokens(rc, gen)
    v = gen.get("verify") or {}
    err = None if ok else json.dumps({"notes": gen.get("notes"), "error": v.get("error"),
                                      "pages": v.get("pages"),
                                      "row_count": len(v.get("rows") or [])}, default=str)
    sample = (v.get("rows") or [None])[0] if ok else None  # no sample on a failed onboard
    store.save_artifact(cpc_id, url, gen["code"], gen["allow_hosts"], gen["notes"],
                        explorer_input=rc, status=status, error=err, tokens=tokens, sample=sample)
    rows, pg = len(v.get("rows") or []), v.get("pages")
    print(f"[tokens] explore={tokens['explore'].get('total', 0)} "
          f"generate={tokens['generate'].get('total', 0)} total={tokens['total']}")
    if ok:
        print(f"[store] saved ACTIVE artifact {cpc_id} for {site} ({rows} rows across {pg} pages)")
    else:
        print(f"[store] saved FAILED artifact {cpc_id} for {site} — code + explorer_input + error "
              f"kept (debug: job-scraper regen {cpc_id})")
    return {"cpc_id": cpc_id, "site": site, "ok": ok, "rows": rows, "pages": pg,
            "total_tokens": tokens["total"]}


def cmd_onboard(args):
    res = _onboard(args.url, dumb=args.dumb, cpc_id=args.cpc_id)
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
              f"   → retry: job-scraper regen {r.get('cpc_id') or r['site']}")
    sys.exit(1 if failed else 0)


def cmd_regen(args):
    from job_scraper.generate.generator import generate
    from job_scraper import store
    art = store.find_artifact(args.cpc_id)
    if not art or not art.get("explorer_input"):
        print("no stored explorer_input for", args.cpc_id)
        sys.exit(1)
    rc = art["explorer_input"]
    if rc.get("blocked"):  # stored explore was a bot-wall bail — regen can't help, re-explore needed
        print(f"[regen] stored explore is BLOCKED ({rc['blocked']}) — nothing to generate from. "
              f"Re-run `job-scraper onboard {art.get('seed_url')}` to explore again.")
        sys.exit(1)
    print(f"[regen] reusing stored explorer_input for {art.get('cpc_id')} ({art.get('seed_url')})")
    gen = generate(rc)
    ok = bool(gen.get("ok") and gen.get("code"))
    status = "active" if ok else "failed"
    tokens = _tokens(rc, gen)
    v = gen.get("verify") or {}
    err = None if ok else json.dumps({"notes": gen.get("notes"), "error": v.get("error"),
                                      "pages": v.get("pages"),
                                      "row_count": len(v.get("rows") or [])}, default=str)
    sample = (v.get("rows") or [None])[0] if ok else None
    store.save_artifact(art["cpc_id"], art["seed_url"], gen["code"], gen["allow_hosts"],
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
    art = store.find_artifact(args.cpc_id)
    if not art:
        print("no artifact")
        sys.exit(1)
    print(run_once(art))


def cmd_exec(args):
    from job_scraper.execute.executor import loop
    loop(interval=args.interval, workers=args.workers)


def cmd_serve(args):
    # The API is stateless — it only writes `queued` rows to Mongo; the onboard-worker loop does
    # the work. So it can safely scale to multiple uvicorn processes (--workers) if ever needed.
    import uvicorn
    uvicorn.run("job_scraper.server:app", host=args.host, port=args.port, workers=args.workers)


def cmd_onboard_worker(args):
    from job_scraper.onboard_worker import loop
    loop(interval=args.interval)


CPC_HELP = "cpc_id (the unique key); also accepts a seed_url or hostname (newest artifact for it)"
DUMB_HELP = "use fast non-AI recon instead of the AI browser explorer"


def main():
    p = argparse.ArgumentParser(
        prog="job-scraper",
        description="Autonomous job scraper: AI builds a per-site scraper once, then it runs "
                    "browserlessly forever.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            commands, grouped:

              inspect one site (saves nothing)
                recon            quick non-AI recon of a URL
                explore          AI browser recon of a URL

              build & store a scraper
                onboard          explore + generate a scraper for one URL
                batch            onboard many URLs from a file
                regen            re-generate from a stored explore (debug a failed site)

              run scrapers
                run              run one stored scraper once
                exec             run each active scraper once per day, on a loop

              long-running services (for the external platform)
                serve            HTTP API that queues onboard requests (stateless)
                onboard-worker   loop that drains the onboard queue, one site at a time

            run `job-scraper <command> -h` for a command's options.
        """),
    )
    sub = p.add_subparsers(title="commands", metavar="<command>", required=True)

    # ---- inspect one site (nothing is saved) -------------------------------------------------
    sp = sub.add_parser("recon", help="quick non-AI recon of a URL")
    sp.add_argument("url")
    sp.set_defaults(fn=cmd_recon)

    sp = sub.add_parser("explore", help="AI browser recon of a URL")
    sp.add_argument("url")
    sp.set_defaults(fn=cmd_explore)

    # ---- build & store a scraper -------------------------------------------------------------
    sp = sub.add_parser("onboard", help="explore + generate a scraper for one URL")
    sp.add_argument("url")
    sp.add_argument("--cpc-id", dest="cpc_id", default=None,
                    help="external CPC id (the unique key); generated as manual_<uuid4> if omitted")
    sp.add_argument("--dumb", action="store_true", help=DUMB_HELP)
    sp.set_defaults(fn=cmd_onboard)

    sp = sub.add_parser("batch", help="onboard many URLs from a file (one per line, # comments)")
    sp.add_argument("file")
    sp.add_argument("--dumb", action="store_true", help=DUMB_HELP)
    sp.add_argument("--skip-existing", action="store_true",
                    help="skip sites that already have an active artifact (resumable)")
    sp.set_defaults(fn=cmd_batch)

    sp = sub.add_parser("regen", help="re-generate from a stored explore (debug a failed site)")
    sp.add_argument("cpc_id", help=CPC_HELP)
    sp.set_defaults(fn=cmd_regen)

    # ---- run scrapers ------------------------------------------------------------------------
    sp = sub.add_parser("run", help="run one stored scraper once")
    sp.add_argument("cpc_id", help=CPC_HELP)
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("exec", help="run each active scraper once per day, on a loop")
    sp.add_argument("--interval", type=int, default=None,
                    help="seconds between due-checks (default EXEC_INTERVAL from .env, else 3600); "
                         "each scraper still runs at most once per UTC day")
    sp.add_argument("--workers", type=int, default=None,
                    help="concurrent scrapers per cycle (default EXEC_WORKERS or 5); each uses a "
                         "2-CPU container (~2*workers cores). 1 = sequential.")
    sp.set_defaults(fn=cmd_exec)

    # ---- long-running services ---------------------------------------------------------------
    sp = sub.add_parser("serve", help="HTTP API that queues onboard requests (stateless)")
    sp.add_argument("--host", default="0.0.0.0")
    sp.add_argument("--port", type=int, default=8000)
    sp.add_argument("--workers", type=int, default=1, help="uvicorn processes (stateless, safe >1)")
    sp.set_defaults(fn=cmd_serve)

    sp = sub.add_parser("onboard-worker", help="loop that drains the onboard queue, one at a time")
    sp.add_argument("--interval", type=int, default=None,
                    help="seconds to wait before re-checking when the queue is empty "
                         "(default ONBOARD_INTERVAL from .env, else 30)")
    sp.set_defaults(fn=cmd_onboard_worker)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
