"""One employer site, searched once per search term."""
import logging
import time

import requests

from .. import health

log = logging.getLogger(__name__)

REFUSALS = (403, 429)


def each_term(source: str, terms: list[str], search, found) -> bool:
    """Call search(term) for every term; `found` is the collection it adds
    to. A search that fails costs only its own results: until 2026-12-16 an
    error threw away the searches before it, and NVIDIA came back empty in 4
    of 12 runs with two good searches in hand.

    A refused search (403, 429) ends the searching, and so do two failures
    in a row. The terms not tried count as failed. Raises when nothing was
    found, for the caller to record. Returns whether the site refused a
    search."""
    errors: list[Exception] = []
    in_a_row, refused, left = 0, False, 0
    for i, term in enumerate(terms):
        try:
            search(term)
            in_a_row = 0
        except Exception as e:  # noqa: BLE001 - one search must not cost the others
            errors.append(e)
            in_a_row += 1
            response = getattr(e, "response", None)
            refused = isinstance(e, requests.HTTPError) and getattr(response, "status_code", 0) in REFUSALS
            log.warning("%s / %r failed: %s", source, term, e)
            if refused or in_a_row == 2:
                left = len(terms) - i - 1
                break
            time.sleep(1)
    if errors:
        cause = errors[-1] if refused else errors[0]
        if not found:
            raise cause
        health.record(source, ok=False, error=cause, tried=len(errors) + left)
        log.warning("SOURCE PARTIAL %s: %d of %d searches failed or were skipped; keeping %d postings",
                    source, len(errors) + left, len(terms), len(found))
    return refused
