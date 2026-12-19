import html
import re
from urllib.parse import urlparse

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}


# Employers whose sources disagree on their own name. Without these, an
# acronym and a spelled-out name key differently and the same posting shows
# up twice (Indeed "Pacific Gas and Electric" vs careers site "PG&E").
# Extend as new variants appear; only ever merge names of the SAME company.
COMPANY_ALIASES = {
    "pge": ("pacific gas", "pg&e", "pge corporation"),
    "sce": ("southern california edison", "edison international"),
    "sdge": ("san diego gas", "sdg&e"),
    "sempra": ("sempra",),
    "google": ("alphabet", "google"),
    "meta": ("meta platforms", "facebook"),
    "amazon": ("amazon", "amazon web services", "aws"),
    "nextera": ("nextera", "florida power & light"),
    "gevernova": ("ge vernova", "general electric vernova"),
    "nextracker": ("nextracker", "nextpower"),   # renamed Nextpower, 2025
    "lges": ("lg energy solution", "lg chem"),
    "servicetitan": ("servicetitan", "service titan"),
    "corescientific": ("core scientific",),
    "appliednova": ("applied digital",),
    # "amd" alone would also match Amdocs; only the spelled-out form maps.
    "amd": ("advanced micro devices",),
    # Axiom is Flex's spin-off. Indeed names it "Axiom Solutions International";
    # the Flex Workday board names its listed postings "Flex (Axiom)".
    "flex": ("flextronics", "flex ltd", "axiom solutions"),
    # Siemens Energy and Siemens Gamesa became Omterra (2026); the old careers
    # host redirects, and posting ids carry over.
    "omterra": ("omterra", "siemens energy", "siemens gamesa"),
}

# Careers hosts renamed with their employer: the same posting ids on both.
HOST_ALIASES = {"jobs.siemens-energy.com": "jobs.omterra.com"}


_GENERIC_FIRST = {
    "a", "american", "national", "united", "general", "first", "global",
    "international", "north", "south", "east", "west", "northern", "southern",
    "eastern", "western", "pacific", "atlantic", "black", "blue", "green",
    "red", "new", "us", "electric", "power", "energy", "data", "advanced",
    "applied", "enterprise", "great", "central", "midwest", "premier",
    "city", "county", "state", "university", "town", "port", "department",
    "york", "jersey", "mexico", "american", "northwest", "southwest",
    "northeast", "southeast", "independent", "public", "regional",
}


def company_key(company: str) -> str:
    """Normalize company for cross-source twin matching (Amazon.com Services
    LLC == Amazon Web Services == Amazon; PG&E == Pacific Gas and Electric)."""
    raw = (company or "").lower()
    for canonical, variants in COMPANY_ALIASES.items():
        if any(v in raw for v in variants):
            return canonical
    c = re.sub(r"\([^)]*\)", " ", raw.replace(".com", ""))   # "(AEP)"
    c = re.sub(r"[^a-z0-9 ]", "", c)
    c = re.sub(r"\b(inc|llc|corp|corporation|company|services|ltd|co|the|and|of)\b", "", c)
    # The first word, unless it is generic: "Black & Veatch" and "Black Hills"
    # or "City of Austin" and "City of Denver" are different employers, so
    # generic words run on to the first distinctive one. At most three, so
    # spellings that differ later ("American Electric Power Service") match.
    words = c.split()
    n = next((i for i, w in enumerate(words) if w not in _GENERIC_FIRST), len(words) - 1)
    return " ".join(words[:min(n, 2) + 1])


def title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())[:40]


def city_key(location: str) -> str:
    """First locality token: 'Herndon, Virginia, USA' == 'Herndon, VA'."""
    return re.sub(r"[^a-z]", "", (location or "").split(",")[0].lower())


def twin_key(company: str, title: str, location: str) -> tuple:
    return (company_key(company), title_key(title), city_key(location))


def source_id(url: str) -> str:
    """The ATS's own id for a posting, from its URL.

    Titles change — an employer renamed a role and it looked like the old
    posting closed and a brand new one appeared. The ATS id is stable
    across renames, so it is the strongest identity we have.
    """
    if not url:
        return ""
    m = re.search(r"[?&](?:gh_jid|jk|jobId|id)=([A-Za-z0-9-]+)", url)
    if m:
        return m.group(1)
    # Radancy-style paths put the id BEFORE the slug: /job/<id>/<title-slug>/
    m = re.search(r"/job/(\d{4,})/", url)
    if m:
        return m.group(1)
    tail = url.rstrip("/").split("/")[-1].split("?")[0]
    # numeric id, uuid, or a requisition code like R24478-1
    if re.fullmatch(r"\d{4,}|[0-9a-f]{8}-[0-9a-f-]{20,}|[A-Z]{1,3}\d{3,}[-\w]*", tail):
        return tail
    m = re.search(r"_([A-Z]{1,3}\d{3,}[-\w]*)$", tail)
    return m.group(1) if m else ""


_WORKDAY_REQ = re.compile(r"\.myworkdayjobs\.com/.*_([^_/]+?)(?:/apply.*)?$", re.I)
_PATH_ID = re.compile(r"/(?:jobs?|results|details|p)/(\d{3,}|[0-9a-f]{12,32})(?:[-/]|$)", re.I)


def posting_key(url: str) -> tuple[str, str] | None:
    """(namespace, id) of a posting, from its link. Two different ids in one
    namespace at one employer are two postings; ids from different
    namespaces say nothing about each other. An employer's requisition code
    ("R2026-2231") is its own namespace, so the careers site and the Workday
    board of one employer compare; any other id belongs to its host."""
    if not url:
        return None
    parts = urlparse(url)
    host, bare = (parts.hostname or "").lower(), url.split("?")[0].split("#")[0].rstrip("/")
    host = HOST_ALIASES.get(host, host)
    m = _WORKDAY_REQ.search(bare)
    if m:
        code = m.group(1)
        # Workday adds -1, -2 when it posts a requisition again. Not the
        # number after a year ("R2026-15").
        short = re.sub(r"-\d{1,2}$", "", code)
        if re.search(r"\d{3}", short) and not re.fullmatch(r"\D*202\d", short):
            code = short
    else:
        code = source_id(url)
        if not code and (p := _PATH_ID.search(bare)):
            code = p.group(1)
        if not code and (p := re.search(r"/([A-Z]{1,3}-\d{3,})$", bare)):   # careers.equinix.com/.../JR-165051
            code = p.group(1)
    if not code:
        return None
    if "gh_jid=" in url or host.endswith("greenhouse.io"):
        return "greenhouse", code
    if p := re.match(r"([A-Za-z]{1,3})-?\d{3,}", code):
        if not re.fullmatch(r"[0-9a-f-]{12,}", code):   # a hex id, not a code
            return "code-" + p.group(1).upper(), code.upper()
    if host.endswith("adp.com") and len(code) > 9:
        host += "/item"   # ADP's board names postings by item, Indeed's links by job number
    return host, code


def listing_key(job) -> tuple:
    """What a fetcher collects postings under: one that several searches
    return is one, two openings advertised in the same words are two."""
    return job.title_id, posting_key(job.url)


class Opening:
    """Which opening a posting is for, as far as its links say."""

    def __init__(self, company: str, title: str, url: str, apply_url: str = "", requisition: str = ""):
        self.company = company_key(company)
        ids = [k for u in (url, apply_url) if (k := posting_key(u))]
        self.ids = set(ids)
        self.reqs = {tuple(requisition.split(":", 1))} if ":" in (requisition or "") else set()
        self.own_ids = {k for k in self.ids if not _aggregator(k[0])}
        # What proves two postings the same, surest first. A Greenhouse
        # requisition does only with the title: SpaceX files several jobs
        # under one.
        self.keys = [(self.company, k) for k in ids] + [
            (self.company, r, title_key(title)) for r in self.reqs]

    @classmethod
    def of(cls, p) -> "Opening":
        """From a Job or a state record. An apply link borrowed from another
        copy says nothing about this one."""
        if isinstance(p, dict):
            return cls(p.get("company", ""), p.get("title", ""), p.get("url", ""),
                       p.get("apply_url", "") if p.get("apply_url_own") else "", p.get("requisition", ""))
        return cls(p.company, p.title, p.url, p.apply_url, p.requisition)

    def differs(self, other: "Opening") -> bool:
        """Known to be two openings: ids that can be compared, and none in
        common. An aggregator's ids never can: Indeed lists one opening
        under many."""
        if self.ids & other.ids or self.reqs & other.reqs:
            return False
        spaces = lambda ids: {ns for ns, _ in ids}  # noqa: E731
        return bool(spaces(self.reqs) & spaces(other.reqs)
                    or spaces(self.own_ids) & spaces(other.own_ids))


def group_key(company: str, title: str) -> tuple:
    """Same company + title = ONE opening, however many metros it is posted
    to, unless the employer's ids say otherwise (Opening.differs). Employers and aggregators syndicate a single req city-by-city (a
    remote role appeared in 19 cities), which is the main source of visible
    duplicates. Extra locations are kept on the surviving record."""
    return (company_key(company), title_key(title))


def strip_html(text: str) -> str:
    text = html.unescape(text or "")
    # Again after the tags: Greenhouse escapes its HTML, entities included.
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


# Words that mark a dollar figure as something other than the salary.
NOT_SALARY = re.compile(r"\b(?:bonus|relocation|signing|sign-on|stipend|budgets?|purchases?|contracts?"
                        r"|projects?|portfolio|revenue)\b", re.I)


def not_salary(text: str, at: int) -> bool:
    """Whether the sentence leading up to the figure at `at` says it is a
    bonus, a budget or the like."""
    return bool(NOT_SALARY.search(text[max(0, at - 60):at].rsplit(". ", 1)[-1]))


def extract_pay(text: str) -> str:
    """Pull a salary range out of free text (US pay-transparency style)."""
    if not text:
        return ""
    # "Minimum: $126,000 ... Maximum: $200,000" (PG&E and other utilities):
    # the first pair is the posting's headline locality.
    # Also "Minimum Base Salary (Bay Area) $140,000.00 ... Maximum ..." and
    # "CA Minimum, $161,520 CA Maximum, $207,504".
    # Only in a pay context, so a "Minimum $5,000 relocation" line is not
    # read as salary; an hourly unit after the maximum is kept.
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)  # zero-width spaces ("$\u200b122,000")
    for m in re.finditer(r"\bMin(?:imum)?\b[^$]{0,40}\$\s?(\d[\d,]*(?:\.\d+)?)"
                         r"(?:(?!\bMin(?:imum)?\b).){0,160}?"  # a pair never spans another minimum
                         r"\bMax(?:imum)?\b[^$]{0,40}\$\s?(\d[\d,]*(?:\.\d+)?)", text, re.S | re.I):
        if re.search(r"bonus|relocation|signing|stipend", m.group(0), re.I):
            continue
        label = m.group(0)[:m.group(0).find("$")]  # "Minimum Base Salary (Bay Area)"
        if not re.search(r"\b(?:salary|pay|compensation|wages?)\b",
                         text[max(0, m.start() - 600):m.start()] + label, re.I):
            continue
        lo, hi = (re.sub(r"\.00$", "", g) for g in m.groups())
        hourly = re.match(r"\s*(?:per hour|/\s?h(?:ou)?r|hourly)", text[m.end():m.end() + 20], re.I)
        return f"${lo}–${hi}" + ("/hr" if hourly else "")
    m = re.search(
        r"(?:USD\s?)?\$\s?\d[\d,.]*\s?[kK]?\s?(?:[-–—]|to)\s?"
        r"(?:USD\s?)?\$?\s?\d[\d,.]*\s?[kK]?(?:\s?(?:per|/)\s?\w+)?",
        text)
    if not m:  # "240,000 USD - 442,000 USD" (NVIDIA): the currency follows
        usd = re.search(r"\b(\d{2,3},\d{3})\s?USD\s?(?:[-–—]|to)\s?(\d{2,3},\d{3})\s?USD\b", text)
        if usd:
            return f"${usd.group(1)}–${usd.group(2)}"
    if not m:
        # "$99,900.00 USD - $137,400.00 USD" (Flex) and "between $98,400.00
        # and $164,000.00" (GE Vernova). Only after a pay word, and not for
        # a bonus or a budget.
        for r in re.finditer(r"(?:\$\s?(\d{2,3},\d{3})(?:\.\d+)?\s?USD\s?(?:[-–—]|to)\s?\$\s?(\d{2,3},\d{3})"
                             r"|\bbetween\s+\$\s?(\d{2,3},\d{3})(?:\.\d+)?\s+and\s+\$\s?(\d{2,3},\d{3}))"
                             r"(?!,\d|\s?(?:million|billion))", text, re.I):
            if (re.search(r"\b(?:salary|pay|compensation|wages?)\b", text[max(0, r.start() - 400):r.start()], re.I)
                    and not not_salary(text, r.start())):
                lo, hi = (g for g in r.groups() if g)
                return f"${lo}–${hi}"
    if not m:  # single figure, only if clearly a salary-sized amount
        m = re.search(r"\$\s?\d{2,3},\d{3}(?:\.\d+)?", text)
    return re.sub(r"\s+", " ", m.group(0)).strip() if m else ""


# Work-arrangement phrasing only. A bare word misfires in this field:
# "remote diagnostics", "remotely monitored", "hybrid inverter", "hybrid
# (PV + BESS)", "on-site generation" describe products and plants, not where
# the job is done (Tesla Staff PM, 2026-10-23: "remote diagnostics" made a
# Palo Alto role read remote; 449 of 624 remote labels had no remote
# location).
_REMOTE = re.compile(
    r"\b(?:fully|100%|completely|entirely)\s+remote\b(?![-\s]?(?:controlled|operated|monitor\w*|sensing|access))"
    r"|\bremote[- ](?:first|eligible|friendly|based|position|role|job|work(?:ing)?\b"
    r"|opportunit\w*|option|candidates?)\b"
    r"|\bwork(?:ing)?\s+(?:fully\s+|100%\s+)?remote(?:ly)?\b"
    r"|\b(?:role|position|job|work)\s+(?:can|may|will)\s+be\s+(?:performed\s+|done\s+|based\s+)?remote(?:ly)?\b"
    r"|\b(?:is|as)\s+an?\s+(?:fully\s+)?remote\s+(?:role|position|job|opportunity)\b"
    r"|\bthis\s+(?:role|position|job)\s+is\s+(?:fully\s+)?remote\b"
    r"|\bwork\s+from\s+(?:home|anywhere)\b|\bwfh\b"
    r"|\bremote\s*(?:\(|-|,|/)\s*(?:us|usa|u\.s\.|united states|north america)\b"
    r"|\bopen\s+to\s+remote\b", re.I)
_NOT_REMOTE = re.compile(
    r"\b(?:not|non)[- ](?:a\s+)?remote\b|\bremote\s+work\s+is\s+not\b"
    r"|\bno\s+remote\b|\bnot\s+eligible\s+for\s+remote\b", re.I)
_HYBRID = re.compile(
    r"\bhybrid\s+(?:work(?:ing|place)?|schedule|role|position|model|arrangement"
    r"|opportunity|setting|policy|basis|in-office)\b"
    r"|\b(?:is|as)\s+an?\s+hybrid\s+(?:role|position|job)\b"
    r"|\b(?:role|position|job|schedule)\s+is\s+(?:a\s+)?hybrid\b|\bhybrid\s+mobility\b"
    r"|\bwork\s+(?:location|arrangement|type)\s*:\s*hybrid\b"
    r"|\b(?:[1-4]|one|two|three|four)\s*(?:\+\s*)?days?\s+(?:per|a|each)\s+week\s+(?:in|on)[- ]"
    r"(?:the\s+)?(?:office|site)\b"
    r"|\b(?:[1-4]|one|two|three|four)\s*(?:\+\s*)?days?\s+(?:in|on)[- ](?:the\s+)?(?:office|site)\b", re.I)
# Statements that settle on-site even if a remote phrase appears too
# ("on-site; occasional work from home allowed").
_ONSITE_FIRM = re.compile(
    r"\b(?:fully|100%|5\s+days(?:\s+(?:per|a)\s+week)?)\s+(?:on-?\s?site|in[- ](?:the[- ])?office|in[- ]person)\b"
    r"|\bthis\s+(?:role|position|job)\s+is\s+(?:fully\s+)?(?:on-?\s?site|in[- ]office|in[- ]person)\b"
    r"|\b5\s+days\s+(?:per\s+week\s+|a\s+week\s+)?in\s+(?:the\s+)?office\b", re.I)
_ONSITE = re.compile(
    r"\b(?:on-?\s?site|in[- ]office|in[- ]person)\s+(?:role|position|job|requirement"
    r"|presence|attendance|schedule|basis)\b"
    r"|\b(?:work(?:ing)?|report(?:ing)?)\s+(?:on-?\s?site|in[- ](?:the[- ])?office)\b", re.I)
# In a title the word must be marked as the arrangement: "(Remote)",
# "Remote - Texas", "- Hybrid"; "Remote Sensing Scientist" and "Hybrid
# Inverter Engineer" are fields, not arrangements.
_TITLE_MODE = re.compile(r"\(\s*(remote|hybrid)\b|\b(remote|hybrid)\s*\)|[-–|,/]\s*(remote|hybrid)\b"
                         r"|^\s*(remote|hybrid)\s*[-–|,:]", re.I)


def infer_work_mode(title: str, location: str, description: str) -> str:
    """Best-effort onsite/hybrid/remote from text; structured fields win
    over this in the fetchers that have them. A location is literal
    ("Remote - Texas"), so a bare word counts there; a title needs the
    word marked as the arrangement (_TITLE_MODE); a description needs
    work-arrangement phrasing (_REMOTE, _HYBRID, _ONSITE)."""
    loc = (location or "").lower()
    if "hybrid" in loc:
        return "hybrid"
    if "remote" in loc:
        return "remote"
    m = _TITLE_MODE.search(title or "")
    if m:
        return next(g for g in m.groups() if g).lower()
    desc = description or ""
    if _HYBRID.search(desc):
        return "hybrid"
    if _ONSITE_FIRM.search(desc):
        return "onsite"
    if _REMOTE.search(desc) and not _NOT_REMOTE.search(desc):
        return "remote"
    if _ONSITE.search(desc):
        return "onsite"
    return ""


def legacy_text_mode(mode: str, description: str) -> bool:
    """Whether a stored mode is what the pre-2026-10-23 text rules (and
    jobspy's is_remote) would have read from this description: a bare
    "remote", "hybrid" or "on-site" anywhere. Records from before
    work_mode_by carry no provenance; one this explains came from those
    rules and may be recomputed, any other came from the scorer."""
    desc = (description or "").lower()
    return {"remote": "remote" in desc or "work from home" in desc,
            "hybrid": "hybrid" in desc,
            "onsite": bool(re.search(r"\bon-?\s?site\b", desc))}.get(mode, False)


ROLE_MARKERS = (
    "what you'll do", "what you will do", "responsibilities", "the role",
    "in this role", "about the role", "about this role", "your impact",
    "position summary", "job summary", "key duties", "what you'll bring",
    "qualifications", "requirements", "you will",
)


_PIECE = re.compile(r"(?<=[.!?:;])\s+|\s+[•·●▪*-]\s+")   # sentence ends and bullets


def _pieces(text: str):
    """(start, end) of each sentence or bullet."""
    at = 0
    for m in _PIECE.finditer(text):
        if m.start() > at:
            yield at, m.start()
        at = m.end()
    if at < len(text):
        yield at, len(text)


def _piece_key(text: str) -> str:
    return re.sub(r"\W", "", text.lower())[:160]


_LEVEL = re.compile(r"\b(?:senior|sr|junior|jr|staff|principal|lead|associate|i{1,3}|iv|v|\d+)\b\.?")


def _role_family(title: str) -> str:
    """'Sr. Solar Tech II - Austin, TX' and 'Solar Tech (Night)' are one."""
    base = re.split(r"\s[-–—|]\s|[,(/]", title.lower())[0]
    return re.sub(r"\W", "", _LEVEL.sub("", base)) or _piece_key(title)


def shared_text(jobs) -> dict[str, set[str]]:
    """Per company, the sentences that say nothing about one job: those found
    under at least four of its role titles and 15% of them (company
    introductions, benefits, legal notices). One role posted for several
    cities or levels counts once, since its duties repeat too. The share
    matters for SpaceX, whose many technician roles have duties in common."""
    titles: dict[str, set] = {}
    where: dict[str, dict[str, set]] = {}
    for j in jobs:
        if not j.description:
            continue
        company, title = company_key(j.company), _role_family(j.title)
        titles.setdefault(company, set()).add(title)
        found = where.setdefault(company, {})
        for a, b in _pieces(j.description):
            key = _piece_key(j.description[a:b])
            if len(key) > 20:
                found.setdefault(key, set()).add(title)
    return {c: {k for k, t in found.items() if len(t) >= max(4, 0.15 * len(titles[c]))}
            for c, found in where.items()}


def role_excerpt(description: str, limit: int, shared: set[str] | frozenset = frozenset()) -> str:
    """Excerpt the part of a posting that describes the ROLE.

    Many postings open with company boilerplate ("About X…") long enough to
    consume the whole prompt budget, starving the scorer of actual scope —
    which then reads as "scope unclear" and depresses the band. When a
    role-content marker appears after leading boilerplate, start there.

    A marker can also sit in the closing text: 113 of Fluidstack's 212
    postings were scored on "You will receive a confirmation email..."
    (2026-12-16). So the excerpt never starts too late to fill `limit`, and
    when less than half as much of it is about this job as of the best
    passage, going by the company's `shared` text (shared_text), it starts
    at that passage instead.
    """
    if not description or len(description) <= limit:
        return description or ""
    low, last = description.lower(), len(description) - limit
    starts = [low.find(m) for m in ROLE_MARKERS]
    hits = [i for i in starts if i > 150]
    start = min(max(0, min(hits) - 100), last) if hits else 0
    if shared:
        own = [(a, b) for a, b in _pieces(description)
               if len(key := _piece_key(description[a:b])) > 20 and key not in shared]

        def about_the_job(s: int) -> int:
            return sum(max(0, min(b, s + limit) - max(a, s)) for a, b in own)

        best = max((min(a, last) for a, _ in own), key=lambda s: (about_the_job(s), -s), default=start)
        if about_the_job(start) < 0.5 * about_the_job(best):
            start = best
    return description[start:start + limit]


# Sources whose links die on their own schedule, independent of the
# employer's posting.
AGGREGATOR_SOURCES = {"indeed", "glassdoor", "zip_recruiter", "google", "linkedin"}
AGGREGATOR_HOSTS = ("indeed.com", "glassdoor.com", "ziprecruiter.com", "linkedin.com")


def _aggregator(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in AGGREGATOR_HOSTS)


_WORKDAY_SITE = re.compile(r"^(https://([^/]+\.myworkdayjobs\.com)/(?:[a-z]{2}-[a-z]{2}/)?)"
                           r"([^/]+)(/job/.+)$", re.I)


def workday_public_url(url: str, boards: list[dict]) -> str:
    """A Workday posting link moved to a site whose pages open in a browser.
    Indeed's apply links for some tenants name a site with no public pages
    (Flex and Axiom, 2026-12-14: .../flextronics/job/... answers "Page not
    found" while .../Careers/job/... shows the posting; the job API answers
    under both, so liveness checks are unaffected). A board's "site_aliases"
    lists such site names; a link under one is moved to the board's "site".
    Host and site are compared without case. Any other link is returned
    unchanged."""
    m = _WORKDAY_SITE.match(url or "")
    if not m:
        return url
    prefix, host, site, rest = m.groups()
    for board in boards:
        aliases = {a.lower() for a in board.get("site_aliases", ())}
        if board.get("host", "").lower() == host.lower() and site.lower() in aliases:
            return f"{prefix}{board['site']}{rest}"
    return url


def best_link(rec: dict) -> str:
    """The link a person should click. An aggregator copy dies on its own
    schedule, so when an aggregator record carries the employer's own apply
    link, that is the one shown. rec["url"] stays the aggregator's: expiry
    checks the listing through it."""
    apply = rec.get("apply_url") or ""
    if rec.get("source") in AGGREGATOR_SOURCES and apply.startswith("http"):
        host = (urlparse(apply).hostname or "").lower()
        if not _aggregator(host):
            return apply
    return rec.get("url", "")


_PAY_UNITS = ((r"/\s?h|hour", 2080), (r"/\s?d\b|daily|\bday\b", 260),
              (r"/\s?w|week", 52), (r"/\s?mo|month", 12), (r"/\s?y|year|annual", 1))


def pay_max_yearly(pay: str) -> float | None:
    """The top of a posted pay range in yearly dollars, or None when no
    figure can be read. '$113,000–$165,000/yr' 165000, '$45–$60/hr'
    124800, '$150,000 - 190,000' 190000, '$160-190K' 190000. Text after a
    '+' (bonus, per diem) is ignored; a K at the end applies to the whole
    range; figures under $1,000 with no unit read as hourly; a zero
    placeholder ('$00,000 - 00,000') reads as nothing."""
    pay = re.split(r"\+|\bplus\b", pay or "", maxsplit=1)[0]
    start = pay.find("$")
    if start < 0:
        return None
    nums = re.findall(r"(\d[\d,]*(?:\.\d+)?)\s?([kK])?", pay[start:])
    figures = [(float(n.replace(",", "") or 0), bool(k)) for n, k in nums[:2]]
    if not figures:
        return None
    if figures[-1][1]:   # "$160-190K": the K belongs to both ends
        figures = [(v * 1000 if v < 1000 else v, True) for v, _ in figures]
    else:
        figures = [(v * 1000 if k else v, k) for v, k in figures]
    top = max(v for v, _ in figures)
    if top <= 0:
        return None
    unit = next((n for pat, n in _PAY_UNITS if re.search(pat, pay, re.I)),
                2080 if top < 1000 else 1)
    return top * unit
