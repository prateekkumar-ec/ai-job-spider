"""job_url uniquification: null/duplicate urls get a unique, harmless #fragment; real per-job
urls are left untouched; the synthetic flag is set only when we changed the url."""
from job_scraper.normalize import normalize, url_needs_fix, _unique_url

SEED = "https://app.example.io/jobs"


def _row(title, url, desc="a real description"):
    return {"job_title": title, "job_description": desc, "job_url": url}


# --- the judge: url_needs_fix -------------------------------------------------------------------
def test_judge_null_url_needs_fix():
    assert url_needs_fix(None, set()) is True
    assert url_needs_fix("", set()) is True


def test_judge_duplicate_needs_fix():
    dup = {"https://x.com/jobs"}
    assert url_needs_fix("https://x.com/jobs", dup) is True


def test_judge_unique_url_left_alone():
    assert url_needs_fix("https://x.com/jobs/a-1", set()) is False
    assert url_needs_fix("https://x.com/jobs/a-1", {"https://x.com/other"}) is False


def test_judge_document_url_needs_fix():
    # .pdf/.doc/.docx (with or without a query) are rejected by the consumer -> must be fixed.
    for u in ("https://x.com/a.pdf", "https://x.com/a.PDF?dl=1",
              "https://x.com/a.doc", "https://x.com/a.docx?x=1"):
        assert url_needs_fix(u, set()) is True
    # a normal html url with no document extension is left alone.
    assert url_needs_fix("https://x.com/jobs/pdf-designer", set()) is False


# --- _unique_url: harmless fragment, deterministic --------------------------------------------
def test_unique_url_is_fragment_on_base():
    u = _unique_url(SEED, SEED, None, "Senior Engineer", "SF")
    assert u.startswith(SEED + "#")
    assert "senior-engineer" in u


def test_unique_url_uses_seed_when_url_null():
    u = _unique_url(None, SEED, None, "Data Scientist", "Remote")
    assert u.startswith(SEED + "#")


def test_unique_url_deterministic():
    a = _unique_url(SEED, SEED, "42", "Eng", "NYC")
    b = _unique_url(SEED, SEED, "42", "Eng", "NYC")
    assert a == b


def test_unique_url_no_base_returns_original():
    assert _unique_url(None, None, None, "X", "Y") is None


def test_unique_url_document_anchors_on_seed_not_pdf():
    # the pdf must NOT be the base — fall back to the seed HTML page.
    pdf = "https://cdn.example.com/roles/eng.pdf"
    u = _unique_url(pdf, SEED, None, "Eng", "SF")
    assert u.startswith(SEED + "#")
    assert ".pdf" not in u


# --- end-to-end through normalize --------------------------------------------------------------
def test_shared_listing_url_all_uniquified():
    batch = [_row("Frontend Eng", SEED), _row("Backend Eng", SEED)]
    good, dropped = normalize(batch, "cpc", SEED)
    assert dropped == 0
    urls = [r["job"]["job_url"] for r in good]
    assert len(set(urls)) == 2                 # both made distinct
    assert all(u.startswith(SEED + "#") for u in urls)
    assert all(r.get("job_url_synthetic") is True for r in good)


def test_null_url_uniquified_and_flagged():
    good, _ = normalize([_row("Data Scientist", None)], "cpc", SEED)
    assert good[0]["job"]["job_url"].startswith(SEED + "#")
    assert good[0]["job_url_synthetic"] is True


def test_real_per_job_url_untouched_and_unflagged():
    real = "https://x.com/jobs/ml-9"
    good, _ = normalize([_row("ML Eng", real)], "cpc", SEED)
    assert good[0]["job"]["job_url"] == real
    assert "job_url_synthetic" not in good[0]   # flag absent (pruned) when not synthetic


def test_url_appearing_once_is_not_a_duplicate():
    # SEED appears once here -> it is a genuine unique url for this batch -> left alone
    batch = [_row("A", SEED), _row("B", "https://x.com/b"), _row("C", None)]
    good, _ = normalize(batch, "cpc", SEED)
    by_title = {r["job"]["title"]: r for r in good}
    assert by_title["A"]["job"]["job_url"] == SEED          # untouched
    assert "job_url_synthetic" not in by_title["A"]
    assert by_title["C"]["job_url_synthetic"] is True       # null -> synthetic


def test_document_urls_rewritten_to_seed_html_page():
    # real case (cpc 605139): every job_url is a per-role pdf -> each gets a seed-anchored html url,
    # flagged synthetic, kept distinct. Without this the consumer drops the whole job.
    batch = [_row("Consulting Manager", "https://cdn.x.com/career/consulting-manager.pdf"),
             _row("Research Analyst", "https://cdn.x.com/career/research-analyst.pdf")]
    good, dropped = normalize(batch, "cpc", SEED)
    assert dropped == 0
    urls = [r["job"]["job_url"] for r in good]
    assert all(u.startswith(SEED + "#") for u in urls)   # anchored on html seed, not the pdf
    assert not any(".pdf" in u for u in urls)
    assert len(set(urls)) == 2                            # still distinct per job
    assert all(r.get("job_url_synthetic") is True for r in good)


def test_job_ref_independent_of_synthetic_url():
    # two DISTINCT jobs sharing the listing url must get distinct job_refs (ref built from original
    # identity, so uniquifying the url never changes it).
    good, _ = normalize([_row("Frontend Eng", SEED), _row("Backend Eng", SEED)], "cpc", SEED)
    assert good[0]["job_ref"] != good[1]["job_ref"]


def test_identical_identity_rows_collapse():
    # same title+location+id+url and no distinguishing field -> same ref (genuinely one job).
    r = _row("Same", SEED)
    good, _ = normalize([dict(r), dict(r)], "cpc", SEED)
    assert good[0]["job_ref"] == good[1]["job_ref"]
