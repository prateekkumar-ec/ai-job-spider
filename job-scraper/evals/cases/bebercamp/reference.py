from hitweb import Web
from lxml import html


def scrape():
    web = Web()
    url = 'https://www.bebercamp.com/work-at-beber-jobs'

    try:
        r = web.get(url)
        tree = html.fromstring(r.text)
        items = tree.cssselect('.job-accordeon')
    except Exception:
        return

    batch = []
    for item in items:
        try:
            title_el = item.cssselect('.faq5_question .text-size-medium.text-weight-bold')
            desc_el = item.cssselect('.job-description .w-richtext')
            if not title_el or not desc_el:
                continue

            title = title_el[0].text_content().strip()
            desc = html.tostring(desc_el[0], encoding='unicode', method='html')
            if not title or not desc:
                continue

            batch.append({
                'job_title': title,
                'job_id': None,
                'location': None,
                'job_description': desc,
                'job_url': url,
            })
        except Exception:
            continue

    if batch:
        yield batch
