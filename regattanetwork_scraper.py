"""
Regatta Network (regattanetwork.com) results scraper.

URL structure
-------------
Every event has a sequential integer ID. The public event page
(https://www.regattanetwork.com/event/<id>) is a JavaScript shell that loads
its sections in iframes; the results section is a plain server-rendered page:

    https://www.regattanetwork.com/clubmgmt/applet_regatta_results.php?regatta_id=<id>

That one request carries everything stored here: the event name, host club
and dates in the page header, then one block per fleet -- an <h2> with the
fleet name, boat count and races scored, followed by a scoring table
(Pos, Sail, Boat, [Rating], Skipper, Yacht Club, race columns, Total, Pos).
Co-skippers and crew appear in the Skipper cell separated by <br>, and a
<span class="division"> holds a sub-division tag such as "[Red]".

An ID with no event still answers 200, with an empty name ("- Series
Standing") and no tables; an event that has not posted results has a name
but no tables.

Crawling
--------
IDs are scanned upward from a cursor kept in ScraperState
('regattanetwork_next_id'). The cursor moves to just past the last event
found, so trailing empty IDs at the frontier are scanned again next run
(new events take those numbers). A run stops after `max_misses` empty IDs in
a row. Events found are recorded in regattanetwork_checks: finals that have
results are never fetched again; events without results, and events still in
progress, are re-checked while they are recent.

Requests are spaced by `delay` seconds (REGATTANETWORK_DELAY, default 2) and
retried with backoff on 429/5xx, honouring Retry-After. robots.txt allows
all paths for generic user agents.
"""
import logging
import os
import re
import time
from datetime import date, datetime, timedelta

import requests
from bs4 import BeautifulSoup

from clubspot_common import (RateLimitExhausted, parse_retry_after, regatta_status,
                             split_names)
from models import db, RegattaNetworkCheck, ScraperState

logger = logging.getLogger(__name__)

BASE_URL = 'https://www.regattanetwork.com'
RESULTS_URL = BASE_URL + '/clubmgmt/applet_regatta_results.php?regatta_id={id}'
EVENT_URL = BASE_URL + '/event/{id}'
EXTERNAL_PREFIX = 'regattanetwork:'
CURSOR_KEY = 'regattanetwork_next_id'
USER_AGENT = 'RegattaResumeBot/1.0 (+https://github.com/jacktheone0/regatta_resume)'

# Results can change for a while after an event; events without results (or
# still running) are re-checked inside this window, at most once per interval
RECHECK_WINDOW_DAYS = 30
RECHECK_INTERVAL_HOURS = 24


def external_id(event_id):
    return f'{EXTERNAL_PREFIX}{event_id}'


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_MONTH = r'([A-Za-z]+)\.?'
_DATE_PATTERNS = [
    # December 30, 2025-January 02, 2026
    (re.compile(rf'^{_MONTH}\s+(\d{{1,2}}),\s*(\d{{4}})\s*-\s*{_MONTH}\s+(\d{{1,2}}),\s*(\d{{4}})$'),
     lambda m: ((m[1], m[2], m[3]), (m[4], m[5], m[6]))),
    # September 13-October 04, 2026
    (re.compile(rf'^{_MONTH}\s+(\d{{1,2}})\s*-\s*{_MONTH}\s+(\d{{1,2}}),\s*(\d{{4}})$'),
     lambda m: ((m[1], m[2], m[5]), (m[3], m[4], m[5]))),
    # July 19-20, 2017
    (re.compile(rf'^{_MONTH}\s+(\d{{1,2}})\s*-\s*(\d{{1,2}}),\s*(\d{{4}})$'),
     lambda m: ((m[1], m[2], m[4]), (m[1], m[3], m[4]))),
    # September 03, 2022
    (re.compile(rf'^{_MONTH}\s+(\d{{1,2}}),\s*(\d{{4}})$'),
     lambda m: ((m[1], m[2], m[3]), (m[1], m[2], m[3]))),
]


def _to_date(month, day, year):
    for fmt in ('%B %d %Y', '%b %d %Y'):
        try:
            return datetime.strptime(f'{month} {int(day)} {year}', fmt).date()
        except ValueError:
            continue
    return None


def parse_date_range(text):
    """'September 13-October 04, 2026' -> (date(2026, 9, 13), date(2026, 10, 4))"""
    text = re.sub(r'\s+', ' ', (text or '')).strip()
    for pattern, groups in _DATE_PATTERNS:
        match = pattern.match(text)
        if match:
            start, end = groups(match)
            return _to_date(*start), _to_date(*end)
    return None, None


def _clean(text):
    return re.sub(r'\s+', ' ', (text or '').replace('\xa0', ' ')).strip()


def _number(text):
    match = re.search(r'-?\d+(?:\.\d+)?', text or '')
    return float(match.group(0)) if match else None


def _int(text):
    match = re.match(r'\s*(\d+)', text or '')
    return int(match.group(1)) if match else None


def _race_code(text):
    """'77/DNC' -> 'DNC', '[33/RET-AF]' -> 'RET', '5' -> None"""
    match = re.search(r'/\s*([A-Za-z]{2,4})', text or '')
    return match.group(1).upper() if match else None


def _decode(content):
    """The pages declare iso-8859-1 but are served as UTF-8 in practice"""
    if isinstance(content, str):
        return content
    try:
        return content.decode('utf-8')
    except UnicodeDecodeError:
        return content.decode('cp1252', errors='replace')


def _header(soup):
    """(name, club, start_date, end_date) from the page header"""
    name = club = None
    start = end = None
    for h4 in soup.find_all('h4'):
        text = h4.get_text('\n')
        if '|' not in text:
            continue
        lines = [_clean(line) for line in text.split('\n') if _clean(line)]
        joined = ' '.join(lines)
        before, _, dates = joined.rpartition('|')
        start, end = parse_date_range(dates)
        if lines and '|' not in lines[0]:
            name = lines[0]
            rest = ' '.join(lines[1:])
            club = _clean(rest.rpartition('|')[0]) or None
        else:
            club = _clean(before) or None
        break
    if not name and soup.title:
        title = _clean(soup.title.get_text())
        title = re.sub(r'\s*-\s*Series Standing\s*$', '', title)
        name = title or None
    return name, club, start, end


def _fleet_heading(h2):
    """(fleet name, boats, races scored) from a fleet <h2>"""
    anchor = h2.find('a', attrs={'name': True})
    fleet = _clean(anchor.get_text()) if anchor else None
    text = _clean(h2.get_text(' '))
    boats = re.search(r'\(\s*(\d+)\s*boats?\)', text)
    races = re.search(r'(\d+)\s+races?\s+scored', text)
    if not fleet:
        fleet = _clean(text.split('(')[0]) or None
    return fleet, int(boats.group(1)) if boats else None, int(races.group(1)) if races else None


def _header_cells(table):
    for tr in table.find_all('tr'):
        cells = [_clean(td.get_text(' ')) for td in tr.find_all(['td', 'th'], recursive=False)]
        if cells and cells[0].lower() == 'pos' and 'Skipper' in cells:
            return tr, cells
    return None, []


def _people(cell):
    """(names, subdivision) from a Skipper cell: '<br>'-separated, skipper first"""
    subdivision = None
    for span in cell.find_all('span', class_='division'):
        subdivision = _clean(span.get_text()).strip('[]').replace('][', ', ') or None
        span.decompose()
    lines = [_clean(line) for line in cell.get_text('\n').split('\n')]
    return split_names('\n'.join(line for line in lines if line)), subdivision


def _parse_table(table, fleet, boats):
    header_row, headers = _header_cells(table)
    if not header_row:
        return []
    index = {}
    race_columns = []
    for i, header in enumerate(headers):
        key = header.lower()
        if key == 'pos' and 'pos' not in index:
            index['pos'] = i
        elif key in ('boat', 'rating', 'skipper', 'crew', 'yacht club', 'total'):
            index.setdefault(key, i)
        elif 'sail' in key:                      # 'Sail', 'Bow/ Sail'
            index.setdefault('sail', i)
        elif header.isdigit() and 'total' not in index:
            race_columns.append(i)

    rows = []
    for tr in table.find_all('tr'):
        if tr is header_row:
            continue
        cells = tr.find_all('td', recursive=False)
        if len(cells) < len(headers) or not cells:
            continue
        texts = [_clean(td.get_text(' ')) for td in cells]
        if texts[0].lower() == 'pos':
            continue
        place_text = texts[index['pos']] if 'pos' in index else ''
        names, subdivision = _people(cells[index['skipper']])
        crew_names = []
        if 'crew' in index:
            crew_names, _ = _people(cells[index['crew']])
        if not crew_names and len(names) > 1:
            names, crew_names = names[:1], names[1:]
        if not names and not crew_names:
            continue

        race_scores = [texts[i] for i in race_columns if texts[i]]
        codes = {_race_code(score) for score in race_scores}
        code = codes.pop() if race_scores and len(codes) == 1 else None
        placement = None if code else _int(place_text)
        if placement is None and code is None:
            continue

        def col(key):
            return texts[index[key]] if key in index else ''

        rows.append({
            'placement': placement,
            'scoring_code': code,
            'fleet': fleet,
            'fleet_size': boats,
            'subdivision': subdivision,
            'sail_number': col('sail') or None,
            'boat_name': col('boat') or None,
            'club': col('yacht club') or None,
            'points': _number(col('total')),
            'race_scores': race_scores,
            'skippers': names[:1],
            'crew': crew_names,
            'raw': ' | '.join(texts),
        })
    return rows


def parse_results_page(html):
    """
    Parse one applet_regatta_results.php page.

    Returns None when the ID has no event. Otherwise a dict with name, club,
    start_date, end_date and fleets: [{name, boats, races_scored, rows}].
    An event that has not posted results has an empty or rows-less fleets list.
    """
    soup = BeautifulSoup(_decode(html), 'html.parser')
    name, club, start, end = _header(soup)
    if not name:
        return None
    dates_estimated = False
    if start is None:
        # Some events publish no dates ('Club |'); the results' last-update
        # date is the best stand-in for when it was sailed
        updated = re.search(r'last updated:\s*[A-Za-z]+,\s*([A-Za-z]+ \d{1,2}, \d{4})',
                            soup.get_text(' '))
        if updated:
            start, _ = parse_date_range(updated.group(1))
            dates_estimated = start is not None

    # Each scoring table belongs to the fleet heading just before it; a
    # heading with no table (no races scored yet) is a fleet with no rows
    tables = {}
    for table in soup.find_all('table', class_='scoring-table'):
        h2 = table.find_previous('h2')
        if h2 is not None:
            tables.setdefault(id(h2), table)

    fleets = []
    for h2 in soup.find_all('h2'):
        fleet, boats, races = _fleet_heading(h2)
        table = tables.get(id(h2))
        rows = _parse_table(table, fleet, boats) if table is not None else []
        if boats is None and rows:
            boats = len(rows)
            for row in rows:
                row['fleet_size'] = boats
        fleets.append({'name': fleet, 'boats': boats, 'races_scored': races, 'rows': rows})

    return {'name': name, 'club': club, 'start_date': start, 'end_date': end,
            'dates_estimated': dates_estimated, 'fleets': fleets}


def result_dicts(parsed):
    """
    One dict per person per boat, in the shape the shared results store
    (ClubspotScraper._save_result) takes. Fleet -> division and boat_type;
    sub-division tags and per-race scores stay in raw_row_data.
    """
    out = []
    for fleet in parsed.get('fleets', []):
        for row in fleet['rows']:
            everyone = row['skippers'] + row['crew']
            for i, name in enumerate(everyone):
                partners = [n for n in everyone if n != name]
                out.append({
                    'sailor_name': name,
                    'role': 'skipper' if i == 0 and row['skippers'] else 'crew',
                    'placement': row['placement'],
                    'scoring_code': row['scoring_code'],
                    'fleet_size': row['fleet_size'],
                    'boat_type': (row['fleet'] or '')[:100] or None,
                    'division': (row['fleet'] or '')[:50] or None,
                    'points_scored': row['points'],
                    'team_name': (row['club'] or '')[:200] or None,
                    'crew_partner': (', '.join(partners)[:200]) or None,
                    'raw_row_data': row['raw'],
                })
    return out


# ---------------------------------------------------------------------------
# Polite HTTP client
# ---------------------------------------------------------------------------

class PoliteClient:
    """GETs spaced by `delay` seconds, retried with backoff on 429/5xx/network errors"""

    def __init__(self, delay=None, max_attempts=5, timeout=30, sleep=time.sleep, session=None):
        self.delay = float(os.environ.get('REGATTANETWORK_DELAY', '2')) if delay is None else delay
        self.max_attempts = max_attempts
        self.timeout = timeout
        self.sleep = sleep
        self.session = session or requests.Session()
        self.session.headers.update({'User-Agent': USER_AGENT})
        self._last = None

    def _pace(self):
        if self._last is not None:
            wait = self.delay - (time.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = time.monotonic()

    def get(self, url):
        backoff = max(self.delay, 1.0)
        for attempt in range(1, self.max_attempts + 1):
            self._pace()
            try:
                response = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as e:
                logger.warning(f'{url}: {e} (attempt {attempt}/{self.max_attempts})')
                self.sleep(backoff)
                backoff *= 2
                continue
            if response.status_code == 429 or response.status_code >= 500:
                wait = parse_retry_after(response.headers.get('Retry-After')) or backoff
                logger.warning(f'{url}: HTTP {response.status_code}; waiting {wait:.0f}s '
                               f'(attempt {attempt}/{self.max_attempts})')
                self.sleep(min(wait, 600))
                backoff *= 2
                continue
            response.raise_for_status()
            return response.content
        raise RateLimitExhausted(f'Gave up on {url} after {self.max_attempts} attempts')


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------

class RegattaNetworkScraper:
    def __init__(self, client=None, today=None):
        # The ClubSpot scraper owns the shared save logic for regattas/results
        # (identity rules, final vs in-progress upserts); reuse it as-is.
        from scraper import ClubspotScraper
        self.store = ClubspotScraper()
        self.client = client or PoliteClient()
        self.today = today or date.today()
        self.stats = self.store.stats
        self.stats.update({'ids_scanned': 0, 'ids_missing': 0, 'events_found': 0,
                           'events_rechecked': 0})

    # -- cursor ------------------------------------------------------------

    @staticmethod
    def get_cursor(default=1):
        state = db.session.get(ScraperState, CURSOR_KEY)
        try:
            return int(state.value) if state and state.value else default
        except ValueError:
            return default

    @staticmethod
    def set_cursor(value):
        state = db.session.get(ScraperState, CURSOR_KEY)
        if state is None:
            state = ScraperState(key=CURSOR_KEY)
            db.session.add(state)
        state.value = str(value)
        state.updated_at = datetime.utcnow()
        db.session.commit()

    # -- one event ---------------------------------------------------------

    def scrape_event(self, event_id):
        """Fetch, parse and store one event. Returns the parsed page, or None if no event."""
        html = self.client.get(RESULTS_URL.format(id=event_id))
        parsed = parse_results_page(html)
        if parsed is None:
            return None
        self.store_event(event_id, parsed)
        return parsed

    def store_event(self, event_id, parsed):
        status = regatta_status(parsed['start_date'], parsed['end_date'], self.today)
        if parsed.get('dates_estimated') and status == 'final' and \
                (self.today - parsed['start_date']).days <= RECHECK_WINDOW_DAYS:
            # No published dates: a recently updated event may be a series
            # still adding races, so keep re-checking it for a while
            status = 'in_progress'
        rows = result_dicts(parsed)
        if rows and parsed['start_date'] is None:
            logger.warning(f'Event {event_id} ({parsed["name"]}): unreadable dates; results not stored')
            rows = []
        if rows:
            fleets = [f['name'] for f in parsed['fleets'] if f['name'] and f['rows']]
            regatta = self.store._get_or_create_regatta({
                'external_id': external_id(event_id),
                'name': (parsed['name'] or 'Unknown Regatta')[:300],
                'location': (parsed['club'] or '')[:200] or None,
                'start_date': parsed['start_date'],
                'end_date': parsed['end_date'],
                'fleet_type': ', '.join(fleets)[:100] or None,
                'status': status,
                'source_url': EVENT_URL.format(id=event_id),
            })
            for row in rows:
                self.store._save_result(row, regatta)
            self.stats['regattas_scraped'] += 1
        else:
            self.stats['regattas_empty'] += 1

        check = db.session.get(RegattaNetworkCheck, event_id) or RegattaNetworkCheck(event_id=event_id)
        check.name = (parsed['name'] or '')[:300] or None
        check.start_date = parsed['start_date']
        check.end_date = parsed['end_date']
        check.status = status
        check.result_count = len(rows)
        check.check_count = (check.check_count or 0) + 1
        check.last_checked_at = datetime.utcnow()
        db.session.add(check)
        db.session.commit()
        logger.info(f'Event {event_id}: {parsed["name"]} ({status}) -> {len(rows)} results')

    # -- what to fetch -----------------------------------------------------

    def due_rechecks(self, now=None):
        """Known events whose results may still change: recent, and not final with results"""
        now = now or datetime.utcnow()
        window_start = self.today - timedelta(days=RECHECK_WINDOW_DAYS)
        checked_before = now - timedelta(hours=RECHECK_INTERVAL_HOURS)
        query = RegattaNetworkCheck.query.filter(
            RegattaNetworkCheck.start_date <= self.today,
            db.func.coalesce(RegattaNetworkCheck.end_date, RegattaNetworkCheck.start_date) >= window_start,
            db.or_(RegattaNetworkCheck.result_count == 0,
                   RegattaNetworkCheck.status != 'final'),
            db.or_(RegattaNetworkCheck.last_checked_at.is_(None),
                   RegattaNetworkCheck.last_checked_at < checked_before),
        ).order_by(RegattaNetworkCheck.event_id)
        return [c.event_id for c in query.all()]

    def run(self, start_id=None, end_id=None, limit=None, max_misses=200, recheck=True):
        """
        Re-check due events, then scan new IDs from the cursor (or start_id)
        until `max_misses` empty IDs in a row, end_id, or `limit` fetches.
        With an explicit start_id the stored cursor is neither used nor moved.
        """
        fetched = 0

        def budget_left():
            return limit is None or fetched < limit

        try:
            if recheck:
                for event_id in self.due_rechecks():
                    if not budget_left():
                        break
                    fetched += 1
                    self.stats['events_rechecked'] += 1
                    self._safe_scrape(event_id)

            explicit = start_id is not None
            event_id = start_id if explicit else self.get_cursor()
            misses = 0
            while budget_left() and (end_id is None or event_id <= end_id):
                if end_id is None and misses >= max_misses:
                    break
                fetched += 1
                self.stats['ids_scanned'] += 1
                if self._known_final(event_id):
                    parsed = True     # stored before and will not change
                else:
                    parsed = self._safe_scrape(event_id)
                if parsed is None:
                    misses += 1
                    self.stats['ids_missing'] += 1
                elif parsed is False:
                    misses = 0        # failed to parse/store; logged, move on
                    if not explicit:
                        self.set_cursor(event_id + 1)
                else:
                    misses = 0
                    self.stats['events_found'] += 1
                    if not explicit:
                        self.set_cursor(event_id + 1)
                event_id += 1
        except RateLimitExhausted as e:
            logger.error(f'Stopping: {e}')
            self.stats['stopped'] = str(e)
        return self.stats

    def _known_final(self, event_id):
        check = db.session.get(RegattaNetworkCheck, event_id)
        return bool(check and check.status == 'final' and check.result_count)

    def _safe_scrape(self, event_id):
        """scrape_event, but a parse/store failure on one event never stops the run"""
        try:
            return self.scrape_event(event_id)
        except RateLimitExhausted:
            raise
        except Exception as e:
            db.session.rollback()
            logger.exception(f'Event {event_id} failed: {e}')
            self.stats['errors'] = self.stats.get('errors', 0) + 1
            return False   # not a miss: the ID exists or is unknown, keep scanning


def run_regattanetwork(**kwargs):
    return RegattaNetworkScraper().run(**kwargs)
