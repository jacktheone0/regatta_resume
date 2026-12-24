"""
Regatta Network scraper: parsing saved results pages (real pages from
regattanetwork.com, trimmed to a few rows), storing them, and the ID crawl.
No network: the HTTP client is a fake that serves the fixtures.
"""
import os
from datetime import date, datetime, timedelta

import pytest

from clubspot_common import RateLimitExhausted
from models import Regatta, RegattaNetworkCheck, Result, Sailor
from regattanetwork_scraper import (CURSOR_KEY, RESULTS_URL, PoliteClient,
                                    RegattaNetworkScraper, parse_date_range,
                                    parse_results_page, result_dicts)

FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'regattanetwork')


def fixture(name):
    with open(os.path.join(FIXTURES, name), 'rb') as f:
        return f.read()


HOT_RUM = fixture('results_31872.html')
JAZZ_CUP = fixture('results_25000_trimmed.html')
JUNIOR = fixture('results_15000_trimmed.html')
MISSING = fixture('missing_33000.html')
# An event that exists but has not posted results: header, no fleets
NO_RESULTS = MISSING.replace(b'<h4> | December 17-17, 2026 </h4>',
                             b'<h4>Winter Frostbite<br> Some Yacht Club | January 10-11, 2027 </h4>')


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('text, expected', [
    ('September 13-October 04, 2026', (date(2026, 9, 13), date(2026, 10, 4))),
    ('July 19-20, 2017', (date(2017, 7, 19), date(2017, 7, 20))),
    ('September 03, 2022', (date(2022, 9, 3), date(2022, 9, 3))),
    ('December 30, 2025-January 02, 2026', (date(2025, 12, 30), date(2026, 1, 2))),
    ('  August 04-05, 2012 ', (date(2012, 8, 4), date(2012, 8, 5))),
    ('not a date', (None, None)),
])
def test_parse_date_range(text, expected):
    assert parse_date_range(text) == expected


def test_sample_event_header_and_fleet():
    page = parse_results_page(HOT_RUM)
    assert page['name'] == '2026 Hot Rum Racing Series'
    assert page['club'] == 'Kelowna Yacht Club'
    assert (page['start_date'], page['end_date']) == (date(2026, 9, 13), date(2026, 10, 4))
    assert len(page['fleets']) == 1
    fleet = page['fleets'][0]
    assert (fleet['name'], fleet['boats'], fleet['races_scored']) == ('PHRF', 24, 3)


def test_sample_event_rows():
    rows = parse_results_page(HOT_RUM)['fleets'][0]['rows']
    assert [(r['placement'], r['skippers'], r['points']) for r in rows] == [
        (1, ['Grant Hardisty'], 5.0), (2, ['Rob Hooton'], 8.0),
        (3, ['Danny Foster'], 9.0), (4, ['Thomas Naylor'], 11.0)]
    first = rows[0]
    assert first['boat_name'] == 'Always Somethin’'   # UTF-8 survives
    assert first['sail_number'] == '150'
    assert first['club'] == 'KYC'
    assert first['race_scores'] == ['1', '2', '2']
    assert first['fleet_size'] == 24   # from the heading, not the rows on the page
    assert first['scoring_code'] is None


def test_crew_subdivision_and_scoring_code():
    rows = parse_results_page(JAZZ_CUP)['fleets'][0]['rows']
    assert rows[0]['subdivision'] == 'O-Sport-Boat_PHRF'
    assert (rows[1]['skippers'], rows[1]['crew']) == (['Alan O’Driscoll'], ['Bryan Wade'])
    dnc = rows[2]
    assert dnc['scoring_code'] == 'DNC' and dnc['placement'] is None
    assert dnc['points'] == 77.0                          # '77T' (tie) -> 77
    assert dnc['subdivision'] == 'D-Non-Spinnaker_PHRF, X-JC'


def test_throwouts_and_one_bad_race_keep_the_series_place():
    rows = parse_results_page(JUNIOR)['fleets'][0]['rows']
    assert rows[1]['race_scores'][0] == '[33/RET-AF]'
    assert (rows[1]['placement'], rows[1]['scoring_code']) == (2, None)
    assert rows[0]['subdivision'] == 'Red'
    assert rows[0]['boat_name'] is None


def test_event_without_published_dates_uses_the_last_update_date():
    page = parse_results_page(HOT_RUM.replace(b'| September 13-October 04, 2026', b'|'))
    assert page['club'] == 'Kelowna Yacht Club'
    assert page['start_date'] == date(2026, 10, 4) and page['dates_estimated']
    assert len(page['fleets'][0]['rows']) == 4


def test_bow_sail_header():
    page = parse_results_page(JUNIOR.replace(b'<b> Sail&nbsp;&nbsp;</b>', b'<b>Bow/ Sail</b>'))
    assert page['fleets'][0]['rows'][0]['sail_number'] == '22233'


def test_missing_event_and_event_without_results():
    assert parse_results_page(MISSING) is None
    page = parse_results_page(NO_RESULTS)
    assert page['name'] == 'Winter Frostbite'
    assert page['fleets'] == []


def test_result_dicts_one_row_per_person():
    people = result_dicts(parse_results_page(JAZZ_CUP))
    assert [(p['sailor_name'], p['role'], p['crew_partner']) for p in people] == [
        ('Ben Landon', 'skipper', None),
        ('Alan O’Driscoll', 'skipper', 'Bryan Wade'),
        ('Bryan Wade', 'crew', 'Alan O’Driscoll'),
        ('mark Watts', 'skipper', 'Paul Watts'),
        ('Paul Watts', 'crew', 'mark Watts')]
    assert people[0]['division'] == 'Overall' and people[0]['fleet_size'] == 76
    assert people[0]['team_name'] == 'Richmond Yacht Club'


# ---------------------------------------------------------------------------
# Storing and crawling
# ---------------------------------------------------------------------------

class FakeClient:
    """Serves fixture pages by event ID; every other ID is a missing event"""

    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def get(self, url):
        event_id = int(url.rsplit('=', 1)[1])
        self.requested.append(event_id)
        page = self.pages.get(event_id, MISSING)
        if isinstance(page, Exception):
            raise page
        return page


def make_scraper(pages, today=date(2026, 12, 18)):
    return RegattaNetworkScraper(client=FakeClient(pages), today=today)


def test_store_sample_event(db):
    scraper = make_scraper({31872: HOT_RUM})
    scraper.run(start_id=31872, end_id=31872, recheck=False)

    regatta = Regatta.query.one()
    assert regatta.external_id == 'regattanetwork:31872'
    assert regatta.name == '2026 Hot Rum Racing Series'
    assert regatta.location == 'Kelowna Yacht Club'
    assert regatta.start_date == date(2026, 9, 13)
    assert regatta.status == 'final'
    assert regatta.source_url == 'https://www.regattanetwork.com/event/31872'
    results = Result.query.order_by(Result.placement).all()
    assert [(r.sailor.name, r.placement, r.fleet_size, r.division) for r in results][:2] == [
        ('Grant Hardisty', 1, 24, 'PHRF'), ('Rob Hooton', 2, 24, 'PHRF')]
    assert results[0].place_text == '1 of 24'
    check = db.session.get(RegattaNetworkCheck, 31872)
    assert (check.result_count, check.status) == (4, 'final')


def test_undated_recent_event_stays_open_for_rechecks(db):
    undated = HOT_RUM.replace(b'| September 13-October 04, 2026', b'|')
    scraper = make_scraper({7: undated}, today=date(2026, 10, 20))
    scraper.scrape_event(7)
    assert Regatta.query.one().start_date == date(2026, 10, 4)
    assert db.session.get(RegattaNetworkCheck, 7).status == 'in_progress'


def test_storing_twice_adds_nothing(db):
    scraper = make_scraper({25000: JAZZ_CUP})
    scraper.scrape_event(25000)
    scraper.scrape_event(25000)
    assert Result.query.count() == 5
    assert Sailor.query.count() == 5
    dnc = Result.query.join(Sailor).filter(Sailor.name == 'mark Watts').one()
    assert (dnc.scoring_code, dnc.placement, dnc.place_text) == ('DNC', None, 'DNC')


def test_crawl_skips_gaps_stops_at_frontier_and_saves_cursor(db):
    pages = {10: JUNIOR, 13: HOT_RUM, 14: NO_RESULTS}
    scraper = make_scraper(pages)
    scraper.set_cursor(10)
    stats = scraper.run(max_misses=3, recheck=False)

    # 10 found, 11-12 missing (gap), 13-14 found, 15-17 missing -> stop
    assert scraper.client.requested == [10, 11, 12, 13, 14, 15, 16, 17]
    assert stats['events_found'] == 3 and stats['ids_missing'] == 5
    assert scraper.get_cursor() == 15            # frontier misses are re-scanned next run
    assert RegattaNetworkCheck.query.count() == 3
    assert Regatta.query.count() == 2            # the event without results stores no regatta


def test_final_events_with_results_are_not_fetched_again(db):
    scraper = make_scraper({1: JUNIOR})
    scraper.run(start_id=1, end_id=1, recheck=False)
    again = make_scraper({1: JUNIOR})
    again.run(start_id=1, end_id=2, recheck=False)
    assert again.client.requested == [2]


def test_recent_event_without_results_is_rechecked(db):
    today = date(2027, 1, 12)
    first = make_scraper({5: NO_RESULTS}, today=today)
    first.run(start_id=5, end_id=5, recheck=False)
    check = db.session.get(RegattaNetworkCheck, 5)
    assert check.result_count == 0
    check.last_checked_at = datetime.utcnow() - timedelta(days=2)
    db.session.commit()

    later = make_scraper({5: NO_RESULTS}, today=today)
    assert later.due_rechecks() == [5]
    later.run(start_id=6, end_id=5)              # nothing to scan; rechecks only
    assert later.client.requested == [5]
    assert db.session.get(RegattaNetworkCheck, 5).check_count == 2

    # An old event is outside the window
    stale = make_scraper({}, today=today + timedelta(days=90))
    assert stale.due_rechecks() == []


def test_rate_limit_stops_the_run_cleanly(db):
    scraper = make_scraper({1: JUNIOR, 2: RateLimitExhausted('HTTP 429')})
    scraper.set_cursor(1)
    stats = scraper.run(recheck=False)
    assert 'stopped' in stats
    assert scraper.get_cursor() == 2             # resumes at the ID that was refused


def test_polite_client_backs_off_and_honours_retry_after():
    class Response:
        def __init__(self, status, headers=None, content=b'ok'):
            self.status_code, self.headers, self.content = status, headers or {}, content

        def raise_for_status(self):
            pass

    class Session:
        headers = {}

        def __init__(self):
            self.responses = [Response(429, {'Retry-After': '7'}), Response(503), Response(200)]

        def get(self, url, timeout):
            return self.responses.pop(0)

    sleeps = []
    client = PoliteClient(delay=0, sleep=sleeps.append, session=Session())
    assert client.get(RESULTS_URL.format(id=1)) == b'ok'
    assert sleeps[0] == 7.0 and len(sleeps) == 2

    always_busy = Session()
    always_busy.responses = [Response(503) for _ in range(3)]
    client = PoliteClient(delay=0, max_attempts=3, sleep=lambda s: None, session=always_busy)
    with pytest.raises(RateLimitExhausted):
        client.get(RESULTS_URL.format(id=1))
