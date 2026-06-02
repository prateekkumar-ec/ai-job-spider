import os
from datetime import datetime, timezone
from pymongo import MongoClient, UpdateOne

_client = None


def _now():
    return datetime.now(timezone.utc).isoformat()


def db():
    global _client
    if _client is None:
        _client = MongoClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017"))
    return _client[os.environ.get("MONGO_DB", "overkill")]


def save_explorer_input(site, explorer_input, seed_url=None):
    # persist a successful explore IMMEDIATELY, before generate runs — so an expensive recon is
    # never lost if generate crashes (e.g. context overflow). Does NOT touch code/status of an
    # existing artifact (status set only on first insert), so it can't clobber a working scraper.
    listing = (explorer_input or {}).get("listing") or {}
    db().artifacts.update_one(
        {"_id": site},
        {"$set": {
            "explorer_input": explorer_input,
            "seed_url": seed_url,
            "total_hint": listing.get("total_hint"),
            "page_size": listing.get("page_size"),
            "explored_at": _now(),
            "updated_at": _now(),
        }, "$setOnInsert": {"created_at": _now(), "status": "explored", "working": False}},
        upsert=True,
    )


def save_artifact(site, code, allow_hosts, seed_url, notes="", model=None,
                  explorer_input=None, status="active", error=None, tokens=None, sample=None):
    listing = (explorer_input or {}).get("listing") or {}
    db().artifacts.update_one(
        {"_id": site},
        {"$set": {
            "code": code,
            "allow_hosts": allow_hosts,
            "seed_url": seed_url,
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
        }, "$setOnInsert": {"created_at": _now()}},
        upsert=True,
    )


def active_artifacts():
    return list(db().artifacts.find({"status": "active"}))


def broken_artifacts():
    return list(db().artifacts.find({"status": "broken"}))


def record_success(site, rows, expected=0, threshold=0.8, force_partial=False):
    pct = (rows / expected) if expected else None
    partial = bool(force_partial or (expected and pct is not None and pct < threshold))
    db().artifacts.update_one({"_id": site}, {"$set": {
        "fail_count": 0,
        "last_success": _now(),
        "last_rows": rows,
        "expected": expected or None,
        "last_success_pct": pct,
        "partial": partial,
        "updated_at": _now(),
    }})
    return pct, partial


def partial_artifacts():
    return list(db().artifacts.find({"partial": True}))


def mark_failure(site, threshold=3):
    art = db().artifacts.find_one_and_update(
        {"_id": site}, {"$inc": {"fail_count": 1}, "$set": {"updated_at": _now()}},
        return_document=True)
    if art and art.get("fail_count", 0) >= threshold:
        db().artifacts.update_one(
            {"_id": site}, {"$set": {"status": "broken", "updated_at": _now()}})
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
    existing = {d["job_ref"]: d.get("content_hash") for d in
                _jobs().find({"job_ref": {"$in": refs}}, {"job_ref": 1, "content_hash": 1})}
    ops = []
    for r in records:
        if existing.get(r["job_ref"], _MISSING) == r.get("content_hash"):
            continue  # unchanged — don't touch updated_at
        ops.append(UpdateOne({"job_ref": r["job_ref"]},
                             {"$set": {**r, "updated_at": now},
                              "$setOnInsert": {"created_at": now}}, upsert=True))
    if not ops:
        return 0
    res = _jobs().bulk_write(ops, ordered=False)
    return res.upserted_count + res.modified_count
