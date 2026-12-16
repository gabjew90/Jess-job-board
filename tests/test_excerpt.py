"""What the scorer is sent must be about the job (issue 406)."""
from src import triage
from src.models import Job
from src.util import role_excerpt, shared_text, strip_html

ABOUT = "We exist to make humanity more free by building compute faster than anyone else. " * 12
LEGAL = ("Our privacy notice explains how we use your data in hiring. " * 30
         + "You will receive a confirmation email once your application has been accepted.")
DUTIES = {
    "Gas Lead": "Negotiate gas supply and transport for each behind-the-meter site before the build starts. ",
    "Solar Manager": "Deliver utility-scale solar next to our campuses from permit to energization. ",
    "Land Lead": "Find powered land and close options with landowners in three states. ",
    "Cost Lead": "Forecast capital spend for every campus and explain each variance. ",
    "Site Counsel": "Draft construction contracts and settle claims before they reach court. ",
}


def posting(title, company="Fluidstack"):
    # Numbered, so each line is its own sentence.
    duties = " ".join(f"{i}. {DUTIES[title]}" for i in range(20))
    return Job(title=title, company=company, location="US", url=f"https://x/{title}", source="ashby",
               description=f"{ABOUT}{duties} {LEGAL}")


JOBS = [posting(t) for t in DUTIES]


def test_a_marker_in_the_closing_text_does_not_hide_the_job():
    """Fluidstack: the only known phrase is in the legal notice."""
    shared = shared_text(JOBS)["fluidstack"]
    for j in JOBS:
        text = role_excerpt(j.description, 1500, shared)
        assert text.count(DUTIES[j.title].strip()) >= 12 and "confirmation email" not in text


def test_the_excerpt_fills_its_room_even_without_shared_text():
    d = ABOUT + DUTIES["Gas Lead"] * 20 + "You will receive a confirmation email."
    text = role_excerpt(d, 1500)
    assert len(text) == 1500 and DUTIES["Gas Lead"].strip() in text


def test_a_good_excerpt_is_left_alone():
    body = "What you'll do: " + " ".join(f"{i}. Own the switchgear roadmap." for i in range(80))
    d = ABOUT + body + LEGAL
    shared = shared_text(JOBS)["fluidstack"]
    assert role_excerpt(d, 1500, shared) == role_excerpt(d, 1500)
    assert "Own the switchgear roadmap" in role_excerpt(d, 1500)


def test_duties_common_to_a_few_of_many_roles_are_not_boilerplate():
    """SpaceX: a family of technician postings shares its duties."""
    many = [Job(title=f"Role {chr(97 + i // 26)}{chr(97 + i % 26)}x", company="SpaceX", location="US", url=f"https://x/{i}", source="greenhouse",
                description=("Install and test structures on the vehicle." if i < 5 else f"Do task number {i} for the team.")
                + " SpaceX was founded to make life multiplanetary.") for i in range(60)]
    shared = shared_text(many)["spacex"]
    assert any("multiplanetary" in s for s in shared) and not any("installandtest" in s for s in shared)


def test_one_role_posted_for_many_cities_keeps_its_duties():
    """Neara lists one role nine times, by city."""
    ads = [Job(title=f"{t} - {c}", company="Neara", location=c, url=f"https://x/{t}{c}", source="ashby",
               description=f"{ABOUT}You will drive adoption of the platform with key customers.")
           for t in ("Value Architect", "Sr. Value Architect II") for c in ("Austin", "Dallas", "Houston", "Denver")]
    ads += [Job(title=t, company="Neara", location="US", url=f"https://x/{t}", source="ashby", description=ABOUT)
            for t in ("Counsel", "Designer", "Recruiter", "Accountant")]
    shared = shared_text(ads)["neara"]
    assert shared and not any("driveadoption" in s for s in shared)


def test_short_and_empty_descriptions_pass_through():
    assert role_excerpt("Short.", 1500, {"short"}) == "Short." and role_excerpt("", 1500) == ""
    assert role_excerpt("x " * 2000, 1500, {"nothing"}) != ""


def test_the_scorer_gets_the_companys_shared_text(monkeypatch):
    sent = []
    monkeypatch.setattr(triage, "SHARED", shared_text(JOBS))
    monkeypatch.setattr(triage, "_run_claude", lambda prompt, model: sent.append(prompt) or '[{"job_id": "x", "band": "weak"}]')
    triage._score_chunk(JOBS[:1], "", "")
    assert DUTIES["Gas Lead"].strip() in sent[0] and "confirmation email" not in sent[0]


def test_entities_inside_escaped_html_are_decoded():
    assert strip_html("&lt;p&gt;Power &amp;amp; Gas&amp;nbsp;Lead&lt;/p&gt;") == "Power & Gas Lead"
