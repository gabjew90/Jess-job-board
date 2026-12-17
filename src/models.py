"""Common Job record all sources normalize into."""
from dataclasses import dataclass, asdict
import hashlib
import re


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


@dataclass
class Job:
    title: str
    company: str
    location: str
    url: str
    source: str
    description: str = ""
    date_posted: str = ""
    pay: str = ""
    work_mode: str = ""  # onsite | hybrid | remote | ""
    priority: bool = False
    # The employer's own apply link, when an aggregator passes one through
    # (Indeed usually does). It names the company's real careers board.
    apply_url: str = ""
    # The employer's requisition, "<source>:<id>", where its board names one
    # apart from the posting (Greenhouse posts one requisition per city).
    requisition: str = ""
    # The state key, when it is not title_id (state.assign_keys).
    key: str = ""

    @property
    def title_id(self) -> str:
        """Company, title and location: the same for a role found via two
        boards, but also for two openings advertised in the same words."""
        key = "|".join(_norm(x) for x in (self.company, self.title, self.location))
        return hashlib.sha1(key.encode()).hexdigest()[:16]

    @property
    def job_id(self) -> str:
        return self.key or self.title_id

    def to_dict(self) -> dict:
        d = asdict(self)
        d["job_id"] = self.job_id
        return d
