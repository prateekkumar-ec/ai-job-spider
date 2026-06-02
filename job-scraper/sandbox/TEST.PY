from hitweb import Web
from lxml import html
import utility

# Function to scrape job listings

def scrape():
    web = Web(impersonate="chrome")  # Use Chrome impersonation to handle dynamic content
    url = "https://musc.career-pages.com/jobs/search?page=1"
    
    # Fetch the first listing page
    r = web.get(url)
    utility.show("status", r.status)
    utility.show("body", r.text[:2000])  # Show more of the body for inspection
    
    # Parse the listing page
    tree = html.fromstring(r.text)
    job_cards = tree.cssselect('.job-search-results .job-card')
    utility.show("job_cards", len(job_cards))
    
    if not job_cards:
        # If no job cards are found, check if there's a script or network call
        scripts = tree.cssselect('script')
        for script in scripts:
            if 'job' in script.text_content().lower():
                utility.show("script", script.text_content()[:500])  # Show part of the script content

# Run the probe
scrape()

# Run the probe
scrape()

if __name__ == "__main__":
    for batch in scrape():
        print(batch)
