import re
import hashlib
from collections import Counter
from typing import Optional, Any, Annotated
from bs4 import BeautifulSoup
from pydantic import BaseModel, StringConstraints, ConfigDict

# required + non-empty (whitespace-stripped). Used for the fields a job MUST have to be saved.
Required = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Coerce(BaseModel):
    # JSON APIs routinely return numbers where we expect strings (job_id=23132767, salary=120000).
    # coerce_numbers_to_str lets int/float/Decimal flow into our str fields instead of dropping the
    # whole record on a type error. (Required title/description still must be present + non-empty.)
    model_config = ConfigDict(coerce_numbers_to_str=True)


class Location(_Coerce):
    name: Optional[str] = None


class Salary(_Coerce):
    value: Optional[str] = None
    min: Optional[str] = None
    max: Optional[str] = None
    unit: Optional[str] = None


class JobContent(_Coerce):
    title: Required                 # must be present + non-empty, else the record is dropped
    job_id: Optional[str] = None
    job_url: Optional[str] = None   # the single, canonical URL of the job's posting page
    description: Required           # must be present + non-empty, else the record is dropped
    posted_date: Optional[str] = None
    employment_type: Optional[str] = None
    location: Location = Location()
    salary: Salary = Salary()
    requirements: Optional[Any] = None
    qualification: Optional[str] = None
    experience: Optional[str] = None
    skills: Optional[Any] = None
    responsibilities: Optional[Any] = None
    benefits: Optional[Any] = None


class Job(_Coerce):
    job_ref: str                    # THE dedup key (sha1 of cpc_id + the job's identity fields)
    cpc_id: str                     # which onboarding/CPC produced this job (also tells the source)
    job: JobContent                 # always supplied by to_job(); no default (JobContent now requires title/description)
    job_url_synthetic: Optional[bool] = None  # True when WE generated job_url (it was null/dup); absent otherwise
    raw: dict[str, Any] = {}        # the exact row the scraper produced — audit of what was retrieved


CANONICAL_KEYS = {
    "job_title", "job_id", "location",
    "salary", "min_salary", "max_salary", "salary_payment_type",
    "job_description", "job_posting_date",
    "employment_type", "requirements", "skills_required", "qualification",
    "experience_required", "benefits",
    "responsibilities", "job_url",
}


_WS = re.compile(r"\s+")


def _clean(v):
    # sanitize a value before storing: strip HTML markup (descriptions often arrive as raw HTML)
    # and collapse runs of whitespace/newlines to single spaces, trimmed. recurses into lists/dicts
    # (skills/requirements may be lists); leaves non-strings (numbers, None) untouched.
    if isinstance(v, str):
        if "<" in v and ">" in v:                 # carries HTML — strip tags down to text
            v = BeautifulSoup(v, "lxml").get_text(" ")
        return _WS.sub(" ", v).strip()
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    return v


def _is_empty(v):
    # "no value" for storage purposes: null, blank string, or a container that pruned to nothing
    return v is None or v == "" or v == {} or v == []


def _compact(v):
    # recursively drop empty fields so stored docs stay lean — no null/{}/[] padding. a nested
    # object that prunes to nothing (e.g. an all-null salary) is removed entirely; one that keeps
    # any real value (e.g. location with just a name) stays.
    if isinstance(v, dict):
        return {k: c for k, val in v.items() if not _is_empty(c := _compact(val))}
    if isinstance(v, list):
        return [c for x in v if not _is_empty(c := _compact(x))]
    return v


_SLUG = re.compile(r"[^a-z0-9]+")


def url_needs_fix(job_url, dup_urls):
    # THE judge: a job_url only needs handling when it carries no per-job identity — it is missing,
    # or it repeats elsewhere in the SAME batch (e.g. a single-page site where every job points at
    # the one listing URL, so the consumer sees them all as duplicates). A url that is unique within
    # the batch is a real per-job link — leave it exactly as scraped.
    return (not job_url) or (job_url in dup_urls)


def _unique_url(job_url, seed_url, job_id, title, location):
    # build a unique + HARMLESS job_url: the real page (the shared/listing url, or the seed when the
    # row had none) + a "#fragment". Fragments are never sent to the server, so it can't redirect or
    # 404 — the listing page still loads. The fragment is deterministic (title slug + a short
    # identity hash), so re-scrapes produce the SAME url (stable dedup) and same-title jobs differ.
    base = (job_url or seed_url or "").split("#")[0].rstrip("/")
    if not base:
        return job_url  # no page to anchor on — can't build one, leave as-is
    slug = _SLUG.sub("-", (title or "").lower()).strip("-")[:60]
    disc = hashlib.sha1(f"{job_id or ''}|{title or ''}|{location or ''}"
                        .encode("utf-8", "ignore")).hexdigest()[:8]
    return base + "#" + "-".join(p for p in (slug, disc) if p)


def to_job(row, cpc_id, dup_urls=frozenset(), seed_url=None):
    # sanitize the canonical values we store; raw (below) keeps the ORIGINAL untouched row so we
    # always know exactly what the scraper retrieved. cleaning runs BEFORE the required check, so a
    # description that is only HTML/whitespace collapses to "" and the row is correctly dropped.
    g = {k: _clean(v) for k, v in row.items() if k in CANONICAL_KEYS}.get

    # job_ref is THE dedup key, namespaced on the CPC id (two cpc_ids may scrape the SAME seed_url,
    # so their jobs must stay distinct). basis = the job's stable identity fields, built from the
    # ORIGINAL job_url, so making the stored url unique below never changes an existing job's ref.
    basis = "|".join(str(g(k) or "") for k in ("job_id", "job_title", "job_url", "location"))
    job_ref = hashlib.sha1(f"{cpc_id}|{basis}".encode("utf-8", "ignore")).hexdigest()

    job_url = g("job_url")
    synthetic = url_needs_fix(job_url, dup_urls)  # null or shared across the batch
    if synthetic:                                 # -> make it unique + harmless, and flag it
        job_url = _unique_url(job_url, seed_url, g("job_id"), g("job_title"), g("location"))

    content = JobContent(
        title=g("job_title"),
        job_id=g("job_id"),
        job_url=job_url,
        description=g("job_description"),
        posted_date=g("job_posting_date"),
        employment_type=g("employment_type"),
        location=Location(name=g("location")),
        salary=Salary(value=g("salary"), min=g("min_salary"),
                      max=g("max_salary"), unit=g("salary_payment_type")),
        requirements=g("requirements"),
        qualification=g("qualification"),
        experience=g("experience_required"),
        skills=g("skills_required"),
        responsibilities=g("responsibilities"),
        benefits=g("benefits"),
    )
    job = Job(job_ref=job_ref, cpc_id=cpc_id, job=content,
              job_url_synthetic=synthetic or None, raw=row)
    # pydantic validated/coerced the shape; prune null/empty so the stored doc stays lean.
    return _compact(job.model_dump())


def normalize(rows, cpc_id, seed_url=None):
    # to_job() raises if the model rejects a row (missing/empty title or description), so only
    # GOOD records end up in `out`. Returns (good, dropped) so the executor can see/act on it.
    # Batch pre-pass: count cleaned job_urls so to_job can tell a SHARED url (repeats in this batch)
    # from a real per-job url, and uniquify only the shared/null ones.
    counts = Counter(u for r in rows if isinstance(r, dict) and (u := _clean(r.get("job_url"))))
    dup_urls = {u for u, n in counts.items() if n > 1}
    out, dropped = [], 0
    for r in rows:
        if not isinstance(r, dict):
            dropped += 1
            continue
        try:
            out.append(to_job(r, cpc_id, dup_urls=dup_urls, seed_url=seed_url))
        except Exception as e:
            # show WHY it dropped (usually a Pydantic error naming the missing/empty field, e.g.
            # title/description) + a short id of the row, so the generated scraper can be fixed.
            ident = r.get("job_title") or r.get("job_url") or r.get("job_id") or "?"
            print(f"  [normalize] dropped row {ident!r}: {type(e).__name__}: {e}", flush=True)
            dropped += 1
    return out, dropped
