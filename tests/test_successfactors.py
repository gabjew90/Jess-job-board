"""SuccessFactors search pages: each posting keeps its own row's location."""
from src import state
from src.models import Job
from src.sources import successfactors as sf

HEADER = """<thead><tr><th id="hdrTitle"><a class="jobTitle sort">Title</a></th>
<th id="hdrLocation" class="hidden-phone"> <span class="jobLocation">
<a id="hdrLocationButton" role="button" class="jobLocation sort" href="/search/?q=x">Location</a></span></th>
<th id="hdrDate"><span class="jobDate"><a class="jobDate sort" href="/search/?q=x">Date</a></span></th></tr></thead>"""


def row(href, title, location, date, date_column=False):
    """One result row as careers.pge.com serves it; jobs.nexteraenergy.com
    adds a desktop date column."""
    extra = (f'<td class="colDate hidden-phone" headers="hdrDate"> <span class="jobDate">{date} </span> </td>'
             if date_column else "")
    return f"""<tr class="data-row"> <td class="colTitle" headers="hdrTitle">
 <span class="jobTitle hidden-phone"> <a href="{href}" class="jobTitle-link">{title}</a> </span>
 <div class="jobdetail-phone visible-phone"> <span class="jobTitle visible-phone">
 <a class="jobTitle-link" href="{href}">{title}</a> </span>
 <span class="jobLocation visible-phone"> <span class="jobLocation"> {location} </span></span>
 <span class="jobDate visible-phone">{date} </span> </div> </td>
 <td class="colLocation hidden-phone" headers="hdrLocation"> <span class="jobLocation"> {location} </span> </td>
 {extra}<td class="hidden-phone"></td> </tr>"""


ROWS = [("/job/Oakland-Data-Scientist-CA-94612/1430000100/", "Data Scientist", "Oakland, CA, US, 94612", "Dec 13, 2026"),
        ("/job/San-Carlos-Relay-Technician-CA-94070/1430821300/", "Relay Technician", "San Carlos, CA, US, 94070", "Dec 12, 2026"),
        ("/job/Fort-Pierce-Solar-&amp;-Battery-Engineer-FL-34945/1421513600/", "Solar &amp; Battery Engineer",
         "Fort Pierce, FL, US, 34945", "Dec 11, 2026")]


def page(date_column):
    return "<table>" + HEADER + "<tbody>" + "".join(row(*r, date_column=date_column) for r in ROWS) + "</tbody></table>"


def test_each_posting_gets_its_own_rows_location_and_date():
    for date_column in (False, True):   # PG&E layout, NextEra layout
        got = sf.parse_rows(page(date_column))
        assert [(t, loc, d) for _, t, loc, d in got] == [
            ("Data Scientist", "Oakland, CA, US, 94612", "Dec 13, 2026"),
            ("Relay Technician", "San Carlos, CA, US, 94070", "Dec 12, 2026"),
            ("Solar & Battery Engineer", "Fort Pierce, FL, US, 34945", "Dec 11, 2026")]
        assert got[2][0] == "/job/Fort-Pierce-Solar-&-Battery-Engineer-FL-34945/1421513600/"


def test_fetch_board_uses_row_locations(monkeypatch):
    class Resp:
        text = page(True)

        def raise_for_status(self):
            pass

    monkeypatch.setattr(sf.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(sf, "_description", lambda url: "")
    monkeypatch.setattr(sf.time, "sleep", lambda s: None)
    jobs = sf.fetch_board({"base": "https://careers.example.com", "company": "PG&E"}, ["data center power"])
    assert {(j.title, j.location, j.date_posted) for j in jobs} == {
        ("Data Scientist", "Oakland, CA, US, 94612", "2026-12-13"),
        ("Relay Technician", "San Carlos, CA, US, 94070", "2026-12-12"),
        ("Solar & Battery Engineer", "Fort Pierce, FL, US, 34945", "2026-12-11")}


def test_a_page_with_postings_but_no_result_rows_fails_the_board():
    import pytest
    html = HEADER + '<a class="jobTitle-link" href="/job/A/1430000100/">Data Scientist</a>'
    with pytest.raises(ValueError):
        sf.parse_rows(html)
    assert sf.parse_rows(HEADER) == []          # no postings at all is not a failure
    with pytest.raises(ValueError):             # rows kept, location markup renamed
        sf.parse_rows(page(True).replace('class="jobLocation"', 'class="jobPlace"'))


def test_repair_rewrites_a_record_from_its_own_row(monkeypatch):
    from scripts import repair_successfactors_locations as repair

    class Resp:
        status_code = 200
        text = page(True)

    monkeypatch.setattr(repair.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(repair.time, "sleep", lambda s: None)
    base = "https://careers.example.com"
    seen = {
        "a": {"source": "successfactors", "active": True, "title": "Solar &amp; Battery Engineer",
              "url": base + "/job/Fort-Pierce-Solar-&amp;-Battery-Engineer-FL-34945/1421513600/",
              "location": "Oakland, CA, US, 94612", "date_posted": "2026-10-01",
              "locations": ["Oakland, CA, US, 94612", "Fresno, CA, US, 93710"]},
        "b": {"source": "successfactors", "active": True, "title": "Gone Role",
              "url": base + "/job/Gone-Role/1400000000/", "location": "Lodi, CA", "locations": ["Lodi, CA"]},
        "c": {"source": "successfactors", "active": False, "title": "Relay Technician",
              "url": base + "/job/San-Carlos-Relay-Technician-CA-94070/1430821300/", "location": "Lodi, CA"},
        "d": {"source": "greenhouse", "active": True, "title": "Data Scientist",
              "url": base + "/job/Oakland-Data-Scientist-CA-94612/1430000100/", "location": "Lodi, CA"},
    }
    counts = repair.repair(seen)
    assert seen["a"] == {"source": "successfactors", "active": True, "title": "Solar & Battery Engineer",
                         "url": base + "/job/Fort-Pierce-Solar-&-Battery-Engineer-FL-34945/1421513600/",
                         "location": "Fort Pierce, FL, US, 34945", "date_posted": "2026-10-01",   # date kept
                         "locations": ["Fort Pierce, FL, US, 34945"]}
    assert seen["b"]["location"] == "Lodi, CA"      # not listed: left for expiry to close
    assert seen["c"]["location"] == "Lodi, CA"      # closed records are not looked up
    assert seen["d"]["location"] == "Lodi, CA"      # another source's record
    assert counts == {"fixed": 1, "not listed": 1}
    undated = {"e": {**seen["c"], "active": True, "date_posted": ""}}
    repair.repair(undated)
    assert undated["e"]["date_posted"] == "2026-12-12"      # filled only when empty

    class Refused:
        status_code = 429
        text = ""

    monkeypatch.setattr(repair.requests, "get", lambda *a, **k: Refused())
    before = dict(seen["a"])
    assert repair.repair(seen) == {"unreadable": 2}          # not counted as "not listed"
    assert seen["a"] == before
