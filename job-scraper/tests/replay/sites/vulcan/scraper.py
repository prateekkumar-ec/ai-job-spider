from hitweb import Web
from utility import js_objects
import re

CANON_KEYS = [
    'job_title', 'job_id', 'location', 'job_description', 'job_url'
]


def _clean(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def scrape():
    web = Web()
    try:
        page = web.get('https://vulcan.ai/jobs', headers={'user-agent': 'Mozilla/5.0'})
        m = re.search(r'assets/index-[^"\']+\.js', page.text)
        if not m:
            return
        js_headers = {
            'user-agent': 'Mozilla/5.0',
            'referer': 'https://vulcan.ai/jobs',
            'origin': 'https://vulcan.ai',
        }
        r = web.get('https://vulcan.ai/' + m.group(0), headers=js_headers)
        # the jobs live in the lazily loaded Jobs-<hash>.js chunk that the main bundle imports
        chunk = re.search(r'assets/Jobs-[^"\']+\.js', r.text)
        if chunk:
            r = web.get('https://vulcan.ai/' + chunk.group(0), headers=js_headers)
        jobs = js_objects(
            r.text,
            ['id', 'title', 'department', 'location', 'locationType', 'compensation', 'type', 'description'],
            keys=True,
        )
        batch = []
        for j in jobs:
            try:
                title = _clean(j.get('title'))
                desc = _clean(j.get('description'))
                if not title or not desc:
                    continue
                rec = {k: None for k in CANON_KEYS}
                rec['job_title'] = title
                rec['job_id'] = _clean(j.get('id'))
                rec['location'] = _clean(j.get('location'))
                rec['job_description'] = desc
                rec['job_url'] = 'https://vulcan.ai/jobs'
                batch.append(rec)
            except Exception:
                continue
        if batch:
            yield batch
    except Exception:
        return
