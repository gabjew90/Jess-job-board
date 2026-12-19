"""Relevance filter, title exclusions, and priority-topic flagging.

Two-tier relevance: generic keywords (energy, power, grid, ...) only count
when they appear in the TITLE — job descriptions are full of boilerplate
("high-energy team", "workplace flexibility") that made description-wide
matching keep nearly everything. Description matches require specific
domain phrases ("battery energy storage", "grid interconnection", ...).
"""
import logging
import re
from functools import lru_cache

from .models import Job

log = logging.getLogger(__name__)


@lru_cache(maxsize=None)
def _term(term: str) -> re.Pattern:
    """A whole-word pattern for one `title_terms` / `description_terms`
    entry, plural included. An entry in capitals ("UPS", "SST", "MV") is an
    abbreviation and matches only in capitals, so "UPS" is not "ups" in
    "groups" or "start-ups"; any other entry matches in any case. Either
    way it must stand as whole words: "MV" is not the "MV" in "MVP"."""
    flags = 0 if term.isupper() else re.I
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?:e?s)?(?![A-Za-z0-9])", flags)


def has_term(text: str, terms) -> bool:
    return any(_term(t).search(text) for t in terms or ())


def domain_title(job: Job, config: dict) -> bool:
    """The title alone names the domain: a `title_keywords` substring or a
    whole-word `title_terms` entry."""
    title = job.title.lower()
    return (any(k.lower() in title for k in config["title_keywords"])
            or has_term(job.title, config.get("title_terms")))


def is_relevant(job: Job, config: dict) -> bool:
    if domain_title(job, config):
        return True
    description = job.description.lower()
    if any(k.lower() in description for k in config["description_keywords"]):
        return True
    if has_term(job.description, config.get("description_terms")):
        return True
    # Rescue rule: curated-company postings whose titles lack energy words
    # (e.g. "Senior Director, Development" at a datacenter developer) — needs
    # BOTH a senior/role-type title signal AND an energy phrase in the
    # description, so company boilerplate alone can't drag in recruiters.
    return (rescue_signal(job.title, config)
            and any(k.lower() in description
                    for k in config.get("rescue_description_keywords", [])))


# Leadership titles are never excluded — "Director, Field Services" must
# survive the "field service" trade-role exclusion.
EXCLUSION_OVERRIDES = ("director", "head of", "vice president", "principal",
                       "chief", "product manager", "program manager",
                       "senior manager")


def is_excluded(job: Job, exclusions: list[str]) -> bool:
    title = job.title.lower()
    if any(o in title for o in EXCLUSION_OVERRIDES):
        return False
    # Word boundaries so "mechanic" can't match "Mechanical", etc.
    return any(re.search(rf"\b{re.escape(e.lower())}\b", title)
               for e in exclusions)


# Not a leadership title for this purpose: a junior one ("Associate
# Director" and "Assistant Vice President" are senior and stay in), or a
# function other than product or the business (finance, procurement, EHS,
# legal, recruiting), whose "Product Line Leader, Global Procurement" or
# "Strategic Finance, Product & Commercialization" the screen may judge.
_NOT_LEADERSHIP = re.compile(
    r"\b(associate|assistant)\b(?! (director|vice president|vp|general manager|head))"
    r"|\b(analyst|specialist|coordinator|scheduler|intern|internship|administrator|apprentice"
    r"|finance|financial|accounting|accountant|procurement|sourcing|purchasing|ehs|safety"
    r"|legal|counsel|recruiting|recruiter|talent|payroll|tax|audit)\b", re.I)


@lru_cache(maxsize=8)
def _leadership(pattern: str) -> re.Pattern | None:
    # A bad pattern in config fails the run loudly rather than turning
    # the protection off unnoticed.
    return re.compile(pattern, re.I) if pattern else None


def leadership_title(title: str, config: dict) -> bool:
    """A product-line, product-portfolio, product-management leadership,
    commercialization or business-unit leadership title (config
    "leadership_title_pattern"), not a junior one. Such a title at a
    monitored employer is never dropped on its title alone: the scorer reads
    the description (screen.apply). Off when the pattern is unset."""
    rx = _leadership(config.get("leadership_title_pattern") or "")
    return bool(rx and rx.search(title or "") and not _NOT_LEADERSHIP.search(title or ""))


def rescue_signal(title: str, config: dict) -> bool:
    """The title carries a leadership or role-type signal: a
    `rescue_title_keywords` substring or a leadership title. Without one, a
    keyword reject is never put to the title screen."""
    low = (title or "").lower()
    return (any(k.lower() in low for k in config.get("rescue_title_keywords", []))
            or leadership_title(title, config))


def is_priority(job: Job, topics: list[str]) -> bool:
    text = f"{job.title} {job.description}".lower()
    return any(t.lower() in text for t in topics)


def apply_filters(jobs: list[Job], config: dict) -> list[Job]:
    # Mission-pure companies (keep_all boards): every posting is on-topic by
    # virtue of the employer; triage sorts fit instead of the keyword filter.
    keep_all_companies = {
        e["company"]
        for key in ("ats_boards", "workday_boards", "successfactors_boards",
                    "career_sites")
        for e in config.get(key, []) if e.get("keep_all")}
    kept = []
    for job in jobs:
        if is_excluded(job, config["title_exclusions"]):
            continue
        if job.company not in keep_all_companies and not is_relevant(job, config):
            continue
        job.priority = is_priority(job, config["priority_topics"])
        kept.append(job)
    # What the whole-word term lists add, so each live run measures them.
    # (Not for single-posting checks such as screen.at_target.)
    if len(jobs) > 1 and (config.get("title_terms") or config.get("description_terms")):
        plain = {**config, "title_terms": [], "description_terms": []}
        added = [j for j in kept if j.company not in keep_all_companies
                 and not is_relevant(j, plain)]
        if added:
            log.info("Keyword filter: %d of %d passes owed to title_terms/description_terms: %s",
                     len(added), len(kept),
                     "; ".join(f"{j.title[:50]} @ {j.company[:25]}" for j in added[:25]))
    return kept
