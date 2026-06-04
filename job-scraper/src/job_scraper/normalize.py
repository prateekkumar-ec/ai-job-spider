import json
import hashlib
from typing import Optional, Any, Annotated
from pydantic import BaseModel, StringConstraints

# required + non-empty (whitespace-stripped). Used for the fields a job MUST have to be saved.
Required = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Location(BaseModel):
    name: Optional[str] = None
    country: Optional[str] = None


class Salary(BaseModel):
    value: Optional[str] = None
    min: Optional[str] = None
    max: Optional[str] = None
    unit: Optional[str] = None


class Category(BaseModel):
    industry: Optional[str] = None
    department: Optional[str] = None
    sub_department: Optional[str] = None


class JobContent(BaseModel):
    title: Required                 # must be present + non-empty, else the record is dropped
    job_id: Optional[str] = None
    url: Optional[str] = None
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


class Job(BaseModel):
    job_ref: str
    source: Optional[str] = None
    source_url: Optional[str] = None
    content_hash: Optional[str] = None
    job: JobContent                 # always supplied by to_job(); no default (JobContent now requires title/description)
    extra: dict[str, Any] = {}
    raw: dict[str, Any] = {}


CANONICAL_KEYS = {
    "job_title", "job_id", "company_name_from_site", "location", "country",
    "salary", "min_salary", "max_salary", "salary_payment_type", "industry",
    "job_description", "job_posting_date", "job_department", "job_sub_department",
    "employment_type", "requirements", "skills_required", "qualification",
    "experience_required", "contract_type", "benefits", "remote_location",
    "responsibilities", "web_url",
}


def to_job(row, seed_url, source_url=None):
    g = {k: v for k, v in row.items() if k in CANONICAL_KEYS}.get
    extra = {k: v for k, v in row.items()
             if k not in CANONICAL_KEYS
             and k not in ("extra", "raw", "_id", "job_ref", "source_url")}
    if isinstance(row.get("extra"), dict):
        extra.update(row["extra"])

    # dedup key namespaced on the SEED URL (one artifact == one seed), so the same job from two
    # different seeds stays distinct.
    basis = "|".join(str(g(k) or "") for k in ("job_id", "job_title", "web_url", "location"))
    job_ref = hashlib.sha1(f"{seed_url}|{basis}".encode("utf-8", "ignore")).hexdigest()

    content = JobContent(
        title=g("job_title"),
        job_id=g("job_id"),
        url=g("web_url"),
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
    content_hash = hashlib.sha1(
        json.dumps({"job": content.model_dump(), "extra": extra},
                   sort_keys=True, default=str).encode("utf-8")).hexdigest()
    job = Job(job_ref=job_ref, source=seed_url,
              source_url=row.get("source_url") or source_url,
              content_hash=content_hash, job=content, extra=extra, raw=row)
    return job.model_dump()


def normalize(rows, seed_url, source_url=None):
    # to_job() raises if the model rejects a row (missing/empty title or description), so only
    # GOOD records end up in `out`. Returns (good, dropped) so the executor can see/act on it.
    out, dropped = [], 0
    for r in rows:
        if not isinstance(r, dict):
            dropped += 1
            continue
        try:
            out.append(to_job(r, seed_url, source_url))
        except Exception:
            dropped += 1
    return out, dropped
