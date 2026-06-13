import hashlib
from typing import Optional, Any, Annotated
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
    country: Optional[str] = None


class Salary(_Coerce):
    value: Optional[str] = None
    min: Optional[str] = None
    max: Optional[str] = None
    unit: Optional[str] = None


class Category(_Coerce):
    industry: Optional[str] = None
    department: Optional[str] = None
    sub_department: Optional[str] = None


class JobContent(_Coerce):
    title: Required                 # must be present + non-empty, else the record is dropped
    job_id: Optional[str] = None
    job_url: Optional[str] = None   # the single, canonical URL of the job's posting page
    description: Required           # must be present + non-empty, else the record is dropped
    posted_date: Optional[str] = None
    employment_type: Optional[str] = None
    contract_type: Optional[str] = None
    remote: Optional[str] = None
    company: Optional[str] = None
    location: Location = Location()
    salary: Salary = Salary()
    category: Category = Category()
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
    extra: dict[str, Any] = {}
    raw: dict[str, Any] = {}


CANONICAL_KEYS = {
    "job_title", "job_id", "company_name_from_site", "location", "country",
    "salary", "min_salary", "max_salary", "salary_payment_type", "industry",
    "job_description", "job_posting_date", "job_department", "job_sub_department",
    "employment_type", "requirements", "skills_required", "qualification",
    "experience_required", "contract_type", "benefits", "remote_location",
    "responsibilities", "job_url",
}


def to_job(row, cpc_id):
    g = {k: v for k, v in row.items() if k in CANONICAL_KEYS}.get
    extra = {k: v for k, v in row.items()
             if k not in CANONICAL_KEYS
             and k not in ("extra", "raw", "_id", "job_ref", "cpc_id", "source_url")}
    if isinstance(row.get("extra"), dict):
        extra.update(row["extra"])

    # job_ref is THE dedup key, namespaced on the CPC id (two cpc_ids may scrape the SAME seed_url,
    # so their jobs must stay distinct). basis = the job's stable identity fields.
    basis = "|".join(str(g(k) or "") for k in ("job_id", "job_title", "job_url", "location"))
    job_ref = hashlib.sha1(f"{cpc_id}|{basis}".encode("utf-8", "ignore")).hexdigest()

    content = JobContent(
        title=g("job_title"),
        job_id=g("job_id"),
        job_url=g("job_url"),
        description=g("job_description"),
        posted_date=g("job_posting_date"),
        employment_type=g("employment_type"),
        contract_type=g("contract_type"),
        remote=g("remote_location"),
        company=g("company_name_from_site"),
        location=Location(name=g("location"), country=g("country")),
        salary=Salary(value=g("salary"), min=g("min_salary"),
                      max=g("max_salary"), unit=g("salary_payment_type")),
        category=Category(industry=g("industry"), department=g("job_department"),
                          sub_department=g("job_sub_department")),
        requirements=g("requirements"),
        qualification=g("qualification"),
        experience=g("experience_required"),
        skills=g("skills_required"),
        responsibilities=g("responsibilities"),
        benefits=g("benefits"),
    )
    job = Job(job_ref=job_ref, cpc_id=cpc_id, job=content, extra=extra, raw=row)
    return job.model_dump()


def normalize(rows, cpc_id):
    # to_job() raises if the model rejects a row (missing/empty title or description), so only
    # GOOD records end up in `out`. Returns (good, dropped) so the executor can see/act on it.
    out, dropped = [], 0
    for r in rows:
        if not isinstance(r, dict):
            dropped += 1
            continue
        try:
            out.append(to_job(r, cpc_id))
        except Exception as e:
            # show WHY it dropped (usually a Pydantic error naming the missing/empty field, e.g.
            # title/description) + a short id of the row, so the generated scraper can be fixed.
            ident = r.get("job_title") or r.get("job_url") or r.get("job_id") or "?"
            print(f"  [normalize] dropped row {ident!r}: {type(e).__name__}: {e}", flush=True)
            dropped += 1
    return out, dropped
