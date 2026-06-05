import os
from datetime import datetime, timezone
from urllib.parse import urlparse
from pymongo import MongoClient, UpdateOne

_client = None


def _now():
    return datetime.now(timezone.utc).isoformat()


def db():
    global _client
    if _client is None:
        _client = MongoClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017"))
        _client.server_info()  # verify connection on startup
        print(
            "[store] connected to MongoDB | URI:",
            os.environ.get("MONGO_URI", "mongodb://localhost:27017"),
        )
    return _client[os.environ.get("MONGO_DB", "job_scraper")]


def _site_of(seed_url):
    return urlparse(seed_url or "").hostname


_artifacts_indexed = False


def _artifacts():
    global _artifacts_indexed
    coll = db().artifacts
    if (
        not _artifacts_indexed
    ):  # seed_url is the unique key; partial so legacy/null rows don't collide
        coll.create_index(
            "seed_url",
            unique=True,
            partialFilterExpression={"seed_url": {"$type": "string"}},
        )
        _artifacts_indexed = True
    return coll


def find_artifact(handle):
    # handle may be the exact seed_url, or a hostname (then the newest artifact for that host).
    return db().artifacts.find_one({"seed_url": handle}) or db().artifacts.find_one(
        {"site": handle}, sort=[("updated_at", -1)]
    )


def save_explorer_input(seed_url, explorer_input):
    # persist a successful explore IMMEDIATELY, before generate runs — so an expensive recon is
    # never lost if generate crashes (e.g. context overflow). Does NOT touch code/status of an
    # existing artifact (status set only on first insert), so it can't clobber a working scraper.
    listing = (explorer_input or {}).get("listing") or {}
    _artifacts().update_one(
        {"seed_url": seed_url},
        {
            "$set": {
                "seed_url": seed_url,
                "site": _site_of(seed_url),
                "explorer_input": explorer_input,
                "total_hint": listing.get("total_hint"),
                "page_size": listing.get("page_size"),
                "explored_at": _now(),
                "updated_at": _now(),
            },
            "$setOnInsert": {
                "created_at": _now(),
                "status": "explored",
                "working": False,
            },
        },
        upsert=True,
    )


def save_artifact(
    seed_url,
    code,
    allow_hosts,
    notes="",
    model=None,
    explorer_input=None,
    status="active",
    error=None,
    tokens=None,
    sample=None,
):
    listing = (explorer_input or {}).get("listing") or {}
    _artifacts().update_one(
        {"seed_url": seed_url},
        {
            "$set": {
                "seed_url": seed_url,
                "site": _site_of(seed_url),
                "code": code,
                "allow_hosts": allow_hosts,
                "notes": notes,
                "explorer_input": explorer_input,
                "total_hint": listing.get("total_hint"),
                "page_size": listing.get("page_size"),
                "sample_job": sample,
                "tokens": tokens,
                "model": model or os.environ.get("OPENAI_MODEL", "gpt-4o"),
                "status": status,
                "working": status == "active",
                "error": error,
                "fail_count": 0,
                "partial": False,
                "updated_at": _now(),
            },
            "$setOnInsert": {"created_at": _now()},
        },
        upsert=True,
    )


def active_artifacts():
    return list(db().artifacts.find({"status": "active"}))


def broken_artifacts():
    return list(db().artifacts.find({"status": "broken"}))


def record_success(seed_url, rows, expected=0, threshold=0.8, force_partial=False):
    pct = (rows / expected) if expected else None
    partial = bool(force_partial or (expected and pct is not None and pct < threshold))
    _artifacts().update_one(
        {"seed_url": seed_url},
        {
            "$set": {
                "fail_count": 0,
                "last_success": _now(),
                "last_rows": rows,
                "expected": expected or None,
                "last_success_pct": pct,
                "partial": partial,
                "updated_at": _now(),
            }
        },
    )
    return pct, partial


def partial_artifacts():
    return list(db().artifacts.find({"partial": True}))


def mark_failure(seed_url, threshold=3):
    art = db().artifacts.find_one_and_update(
        {"seed_url": seed_url},
        {"$inc": {"fail_count": 1}, "$set": {"updated_at": _now()}},
        return_document=True,
    )
    if art and art.get("fail_count", 0) >= threshold:
        _artifacts().update_one(
            {"seed_url": seed_url}, {"$set": {"status": "broken", "updated_at": _now()}}
        )
        return True
    return False


_jobs_indexed = False


def _jobs():
    global _jobs_indexed
    coll = db().jobs
    if not _jobs_indexed:
        coll.create_index("job_ref", unique=True)
        _jobs_indexed = True
    return coll


_MISSING = object()


def save_records(records):
    if not records:
        return 0
    now = _now()
    refs = [r["job_ref"] for r in records]
    existing = {
        d["job_ref"]: d.get("content_hash")
        for d in _jobs().find(
            {"job_ref": {"$in": refs}}, {"job_ref": 1, "content_hash": 1}
        )
    }
    ops = []
    for r in records:
        if existing.get(r["job_ref"], _MISSING) == r.get("content_hash"):
            continue  # unchanged — don't touch updated_at
        ops.append(
            UpdateOne(
                {"job_ref": r["job_ref"]},
                {"$set": {**r, "updated_at": now}, "$setOnInsert": {"created_at": now}},
                upsert=True,
            )
        )
    if not ops:
        return 0
    res = _jobs().bulk_write(ops, ordered=False)
    return res.upserted_count + res.modified_count
