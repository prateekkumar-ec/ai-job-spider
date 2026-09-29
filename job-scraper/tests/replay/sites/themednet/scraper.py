from hitweb import Web
from lxml import html
import json
import utility


def _board_jobs(page_text):
    root = html.fromstring(page_text)
    for script in root.cssselect('script'):
        text = script.text or ''
        if 'jobBoard' not in text:
            continue
        start = text.find('{')
        if start < 0:
            continue
        try:
            payload, _ = json.JSONDecoder().raw_decode(text[start:])
        except (ValueError, TypeError):
            continue
        board = payload.get('jobBoard') if isinstance(payload, dict) else None
        jobs = board.get('jobPostings') if isinstance(board, dict) else None
        if isinstance(jobs, list):
            return jobs
    return []


def _posting_location(posting):
    value = posting.get('jobLocation') if isinstance(posting, dict) else None
    locations = value if isinstance(value, list) else [value]
    found = []
    for place in locations:
        if not isinstance(place, dict):
            continue
        address = place.get('address')
        if not isinstance(address, dict):
            continue
        parts = [address.get(k) for k in ('addressLocality', 'addressRegion', 'addressCountry')]
        text = ', '.join(str(part).strip() for part in parts if part)
        if text and text not in found:
            found.append(text)
    return ' | '.join(found) if found else None


def scrape():
    web = Web()
    board_url = 'https://jobs.ashbyhq.com/mednet'
    try:
        response = web.get(board_url)
        if not response.ok:
            return
        jobs = _board_jobs(response.text)
    except Exception:
        return

    records = []
    for job in jobs:
        try:
            if not isinstance(job, dict):
                continue
            job_id = job.get('id')
            listed_title = job.get('title')
            if not job_id or not listed_title:
                continue
            job_url = board_url + '/' + utility.enc(str(job_id))
            detail_response = web.get(job_url)
            if not detail_response.ok:
                continue
            posting = utility.jobposting(detail_response.text)
            if not isinstance(posting, dict):
                continue
            title = posting.get('title')
            description = posting.get('description')
            if not title or not description or title.strip() != str(listed_title).strip():
                continue
            location = job.get('locationName') or _posting_location(posting)
            secondary = job.get('secondaryLocations')
            if isinstance(secondary, list):
                extra = []
                for place in secondary:
                    if isinstance(place, str):
                        label = place.strip()
                    elif isinstance(place, dict):
                        label = place.get('locationName') or place.get('name')
                        label = label.strip() if isinstance(label, str) else ''
                    else:
                        label = ''
                    if label and label != location and label not in extra:
                        extra.append(label)
                if extra:
                    location = ' | '.join(([location] if location else []) + extra)
            records.append({
                'job_title': title,
                'job_id': str(job_id),
                'location': location,
                'job_description': description,
                'job_url': job_url,
            })
        except Exception:
            continue
    if records:
        yield records
