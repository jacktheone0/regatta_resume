"""
Small fixes: ordinal suffixes past 100, junk ?months= on the coach view,
the home page regatta count, and the admin log feed not pinning a thread.
"""
import re
from datetime import date

import pytest

from models import CollegeResult, HSResult, Sailor, SailorName, ScraperLogEntry, User
from utils import format_placement


@pytest.mark.parametrize('n, expected', [
    (1, '1st'), (2, '2nd'), (3, '3rd'), (4, '4th'),
    (11, '11th'), (12, '12th'), (13, '13th'),
    (21, '21st'), (22, '22nd'), (23, '23rd'),
    (101, '101st'), (102, '102nd'),
    (111, '111th'), (112, '112th'), (113, '113th'),
    (121, '121st'), (211, '211th'),
])
def test_format_placement_suffixes(n, expected):
    assert format_placement(n) == expected


def test_format_placement_none():
    assert format_placement(None) == 'N/A'


@pytest.mark.parametrize('months', ['abc', '', '0', '-5', '99999999999'])
def test_coach_view_tolerates_bad_months(client, db, months):
    sailor = Sailor(name='Jane Doe', name_normalized='jane doe')
    db.session.add(sailor)
    db.session.commit()
    page = client.get(f'/coach-view/{sailor.id}?months={months}')
    assert page.status_code == 200


def _regatta_count(html):
    match = re.search(r'<div class="stat-number">(\d+)</div>\s*'
                      r'<div class="stat-label">Regattas Recorded', html)
    assert match, 'regatta stat card missing'
    return int(match.group(1))


def test_home_page_counts_yearly_repeats_separately(client, db):
    hs = SailorName(name='A Sailor', name_normalized='a sailor', source='hs')
    col = SailorName(name='B Sailor', name_normalized='b sailor', source='college')
    db.session.add_all([hs, col])
    db.session.flush()
    db.session.add_all([
        # Same event two years running: two regattas
        HSResult(sailor_name_id=hs.id, regatta_name='Fall Invite', regatta_date=date(2024, 10, 5)),
        HSResult(sailor_name_id=hs.id, regatta_name='Fall Invite', regatta_date=date(2025, 10, 4)),
        # Two sailors at one event: still one regatta
        HSResult(sailor_name_id=col.id, regatta_name='Fall Invite', regatta_date=date(2025, 10, 4)),
        # College event, plus one whose name also appears in HS but on another date
        CollegeResult(sailor_name_id=col.id, regatta_name='Spring Open', regatta_date=date(2026, 3, 1)),
        CollegeResult(sailor_name_id=col.id, regatta_name='Fall Invite', regatta_date=date(2023, 10, 7)),
        # Same name and date in both tables: one regatta
        CollegeResult(sailor_name_id=col.id, regatta_name='Fall Invite', regatta_date=date(2025, 10, 4)),
    ])
    db.session.commit()
    page = client.get('/')
    assert page.status_code == 200
    assert _regatta_count(page.get_data(as_text=True)) == 4


@pytest.fixture
def admin_client(client, db):
    user = User(email='admin@example.com', role='sailor', is_admin=True, email_verified=True)
    user.set_password('password123')
    db.session.add(user)
    db.session.commit()
    client.post('/login', data={'email': 'admin@example.com', 'password': 'password123'})
    return client


def test_log_stream_returns_one_batch_and_closes(admin_client, db, monkeypatch):
    import app as app_module

    def no_sleep(*_):
        raise AssertionError('log stream should not sleep/hold the connection')
    monkeypatch.setattr('time.sleep', no_sleep)

    db.session.add_all([ScraperLogEntry(level='INFO', message=f'line {i}') for i in range(3)])
    db.session.commit()

    first = admin_client.get('/admin/logs/stream')
    assert first.status_code == 200
    assert first.mimetype == 'text/event-stream'
    body = first.get_data(as_text=True)
    assert body.startswith(f'retry: {app_module.LOG_STREAM_RETRY_MS}\n\n')
    assert [int(i) for i in re.findall(r'^id: (\d+)$', body, re.M)] == [1, 2, 3]

    # Reconnect with Last-Event-ID: only newer lines, or a keepalive
    again = admin_client.get('/admin/logs/stream', headers={'Last-Event-ID': '3'})
    assert 'id: ' not in again.get_data(as_text=True)
    assert ': keepalive' in again.get_data(as_text=True)

    db.session.add(ScraperLogEntry(level='INFO', message='line 4'))
    db.session.commit()
    newer = admin_client.get('/admin/logs/stream', headers={'Last-Event-ID': '3'})
    assert re.findall(r'^id: (\d+)$', newer.get_data(as_text=True), re.M) == ['4']


def test_log_stream_full_batch_asks_for_quick_retry(admin_client, db, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, 'LOG_STREAM_BATCH', 2)
    db.session.add_all([ScraperLogEntry(level='INFO', message=f'line {i}') for i in range(5)])
    db.session.commit()
    body = admin_client.get('/admin/logs/stream?after=0').get_data(as_text=True)
    assert body.startswith('retry: 500\n\n')
    assert len(re.findall(r'^id: ', body, re.M)) == 2
