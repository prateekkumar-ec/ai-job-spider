"""A careers page that states it has no openings: what its daily run reports when the statement is
gone (the company may be hiring, or the page was redesigned), so the site can be onboarded again."""
CHANGED_REASON = "careers_page_changed"
CHANGED_MESSAGE = "the careers page no longer states it has no openings: onboard it again"


def listing_no_openings(art):
    """The verified no-openings statement the explorer recorded for this artifact, or None."""
    return ((art or {}).get("explorer_input") or {}).get("no_openings")
