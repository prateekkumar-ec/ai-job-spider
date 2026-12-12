"""A careers page that states it has no openings. Onboarding verifies the statement with
statement_problem, and the stored daily scraper embeds this whole module and runs the same check,
so it must stay self-contained: standard library and lxml only."""
import re
import unicodedata

from lxml import html as lxml_html

CHANGED_REASON = "careers_page_changed"
CHANGED_MESSAGE = "the careers page no longer states it has no openings: onboard it again"
MIN_TEXT = 6       # "None" alone is too generic to count as evidence
MAX_ELEMENT = 300  # the element is the empty-state message, not a whole section/page
HIDDEN_CLASSES = {"hidden", "d-none", "invisible", "sr-only", "is-hidden", "visually-hidden"}
SHOWN_AT_SIZE = re.compile(r"^(?:(?:sm|md|lg|xl|2xl):(?:block|flex|grid|inline|inline-block|inline-flex|table)"
                           r"|d-(?:sm|md|lg|xl|xxl)-(?:block|flex|grid|inline|inline-block|inline-flex|table))$")
LD_JSON = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)
JOB_POSTING = re.compile(r'"@type"\s*:\s*(?:\[[^\]]*)?"JobPosting"')
XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>")


def norm_text(text):
    return " ".join(unicodedata.normalize("NFKC", text or "").split()).casefold()


def is_hidden(el):
    # the element or an ancestor is hidden in the server HTML, e.g. an empty-state template the
    # page keeps next to a job list that has jobs
    for node in [el, *el.iterancestors()]:
        classes = set((node.get("class") or "").split())
        style = re.sub(r"\s+", "", node.get("style") or "").lower()
        if (node.get("hidden") is not None or (node.get("aria-hidden") or "").lower() == "true"
                or "display:none" in style or "visibility:hidden" in style
                or (HIDDEN_CLASSES & classes and not any(SHOWN_AT_SIZE.match(c) for c in classes))):
            return True
    return False


def statement_problem(raw_html, text, selector):
    """Why the page's server HTML does not show the no-openings statement, or None when it does:
    `text` is on the page, every element `selector` matches is a small, visible element showing it,
    and the page's structured data lists no job postings."""
    if not isinstance(text, str) or not isinstance(selector, str):
        return "no_openings needs text and selector as plain strings"
    want = norm_text(text)
    if len(want) < MIN_TEXT:
        return f"no_openings.text must quote the page's statement (at least {MIN_TEXT} characters)"
    if not selector.strip():
        return "no_openings.selector is required: the element that shows the statement"
    if not raw_html:
        return ("the statement must be in the page's server HTML, which is what the scraper fetches; "
                "this page has none captured, or builds the message with JavaScript")
    if any(JOB_POSTING.search(block) for block in LD_JSON.findall(raw_html)):
        return "the page's structured data (JSON-LD) lists job postings"
    try:
        doc = lxml_html.fromstring(XML_DECL.sub("", raw_html, count=1))
    except Exception as ex:
        return f"the page's server HTML could not be parsed: {ex}"[:200]
    if want not in norm_text(doc.text_content()):
        return (f"the text {text!r} is not in the page's server HTML; copy it exactly from the page "
                "(a message built by JavaScript does not count)")
    try:
        els = doc.cssselect(selector)
    except Exception as ex:
        return f"bad no_openings.selector (use plain CSS): {ex}"[:200]
    if not els:
        return f"no_openings.selector {selector!r} matches nothing in the page's server HTML"
    shown = [norm_text(" ".join(e.itertext())) for e in els]
    if any(want not in s for s in shown):
        return (f"{selector!r} also matches elements without the statement; use a selector that "
                "matches only the element showing it")
    if any(len(s) > MAX_ELEMENT for s in shown):
        return (f"{selector!r} matches a large section, not the statement itself; use the selector "
                "of the element that shows the no-openings message")
    if any(is_hidden(e) for e in els):
        return f"the element {selector!r} is hidden on the page, so it is not what visitors see"
    return None


def checks_statement(code, no_openings):
    """The scraper code refers to the statement's selector, i.e. it checks that element."""
    sel = (no_openings or {}).get("selector")
    return bool(sel and code and (sel in code or repr(sel) in code))


def listing_no_openings(art):
    """The verified no-openings statement the explorer recorded for this artifact, or None."""
    return ((art or {}).get("explorer_input") or {}).get("no_openings")
