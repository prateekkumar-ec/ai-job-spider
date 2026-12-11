from hitweb import Web
from lxml import html
from urllib.parse import urljoin


def scrape():
    web = Web()
    base = 'https://job-boards.anz.greenhouse.io/forourclimate'

    try:
        r = web.get(base)
        root = html.fromstring(r.text)
        items = root.cssselect('tr.job-post')
    except Exception:
        return

    batch = []
    for item in items:
        try:
            a = item.cssselect('a')
            title_el = item.cssselect('p.body--medium')
            loc_el = item.cssselect('p.body__secondary.body--metadata')
            if not a or not title_el or not loc_el:
                continue

            href = a[0].get('href')
            if not href:
                continue
            job_url = href if href.startswith('http') else urljoin(base, href)
            job_id = job_url.rstrip('/').split('/')[-1]

            dr = web.get(job_url)
            if not dr.ok:
                continue
            droot = html.fromstring(dr.text)
            desc_el = droot.cssselect('div.job__description')
            if not desc_el:
                continue
            desc_html = html.tostring(desc_el[0], encoding='unicode', method='html')

            job_title = title_el[0].text_content().strip()
            location = loc_el[0].text_content().strip()
            if not job_title or not desc_html.strip():
                continue

            batch.append({
                'job_title': job_title,
                'job_id': job_id,
                'location': location,
                'job_description': desc_html,
                'job_url': job_url,
            })
        except Exception:
            continue

    if batch:
        yield batch
