"""
Resume presentation: sort orders, styles, the shared page, the builder
preview and link creation.
"""
import re
from datetime import date

import pytest

from models import ProfileClaim, ResumeLink, User
from utils import (ResumeEntry, RESUME_STYLES, group_resume_entries,
                   clean_resume_sort, clean_resume_style)
from test_pages import seed_sailor


def entry(name, d=None, place=None, boats=None, cls=None, code=None):
    return ResumeEntry(key=f'manual:{name}', kind='manual', regatta_name=name,
                       date=d, place_numeric=place, total_boats=boats,
                       boat_or_division=cls, scoring_code=code)


ENTRIES = [
    entry('Bravo Cup', date(2025, 6, 1), 3, 20, '420'),
    entry('alpha Open', date(2026, 5, 1), 1, 8, 'Laser'),
    entry('Charlie Regatta', date(2026, 7, 1), 1, 30, '420'),
    entry('Delta Series', None, None, None, None, code='DNF'),
]


def names(groups):
    return [e.regatta_name for _, rows in groups for e in rows]


def test_date_sort_groups_by_season_newest_first():
    groups = group_resume_entries(ENTRIES, 'date')
    assert [h for h, _ in groups] == ['2026', '2025', 'Undated']
    assert names(groups) == ['Charlie Regatta', 'alpha Open', 'Bravo Cup', 'Delta Series']


def test_best_sort_ranks_place_then_fleet_size_unplaced_last():
    groups = group_resume_entries(ENTRIES, 'best')
    assert groups[0][0] is None
    # Two wins: the 30-boat fleet outranks the 8-boat one
    assert names(groups) == ['Charlie Regatta', 'alpha Open', 'Bravo Cup', 'Delta Series']


def test_class_sort_puts_most_sailed_class_first_other_last():
    groups = group_resume_entries(ENTRIES, 'class')
    assert [h for h, _ in groups] == ['420', 'Laser', 'Other']
    assert names(groups)[:2] == ['Charlie Regatta', 'Bravo Cup']


def test_name_sort_ignores_case():
    assert names(group_resume_entries(ENTRIES, 'name')) == [
        'alpha Open', 'Bravo Cup', 'Charlie Regatta', 'Delta Series']


def test_unknown_values_fall_back():
    assert clean_resume_sort('../evil') == 'date'
    assert clean_resume_sort(None) == 'date'
    assert clean_resume_style('resume_admin') == 'modern'


@pytest.mark.parametrize('style', list(RESUME_STYLES))
def test_shared_resume_renders_every_style(client, db, style):
    sailor, _ = seed_sailor(db)
    db.session.add(ResumeLink(sailor_id=sailor.id, token='t-' + style, template_style=style))
    db.session.commit()
    html = client.get(f'/resume/t-{style}').get_data(as_text=True)
    assert f'rr-sheet rr-{style}' in html
    assert 'Spring Open' in html


def test_shared_resume_viewer_sort_overrides_saved_order(client, db):
    sailor, _ = seed_sailor(db)
    db.session.add(ResumeLink(sailor_id=sailor.id, token='tok', sort_order='date'))
    db.session.commit()

    by_date = client.get('/resume/tok').get_data(as_text=True)
    assert 'rr-group' in by_date and 'by date' in by_date

    by_class = client.get('/resume/tok?sort=class').get_data(as_text=True)
    assert 'by class' in by_class
    # Both 420 rows land under one 420 heading, before Laser
    assert by_class.index('>\n                        420') < by_class.index('Laser\n')

    bogus = client.get('/resume/tok?sort=nope')
    assert bogus.status_code == 200
    assert 'by date' in bogus.get_data(as_text=True)


def group_headings(html):
    return re.findall(r'<th colspan="5" scope="rowgroup">\s*(.+?)\s*<span>', html)


def login_with_claim(client, db, sailor):
    user = User(email='jane@example.com', full_name='Jane Q. Doe', email_verified=True)
    user.set_password('pw')
    db.session.add(user)
    db.session.flush()
    db.session.add(ProfileClaim(user_id=user.id, sailor_id=sailor.id, is_primary=True))
    db.session.commit()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
    return user


def test_builder_preview_renders_unsaved_settings(client, db):
    sailor, _ = seed_sailor(db)
    login_with_claim(client, db, sailor)

    builder = client.get('/resume-builder').get_data(as_text=True)
    assert 'Executive' in builder and 'sortOrder' in builder

    page = client.post('/resume-builder/preview', data={
        'title': 'Junior Sailing Resume',
        'template_style': 'executive',
        'sort_order': 'best',
        'selected_result_ids': ['clubspot:1', 'hs:999999'],   # second isn't hers
    })
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'rr-sheet rr-executive' in html
    assert 'Junior Sailing Resume' in html and 'Jane Q. Doe' in html
    assert 'Download PDF' not in html             # no toolbar in a preview
    assert ResumeLink.query.count() == 0          # nothing saved


def test_builder_preview_with_nothing_selected_is_empty(client, db):
    sailor, _ = seed_sailor(db)
    login_with_claim(client, db, sailor)
    html = client.post('/resume-builder/preview', data={}).get_data(as_text=True)
    assert 'No results selected.' in html


def test_create_link_saves_style_and_sort(client, db):
    sailor, _ = seed_sailor(db)
    login_with_claim(client, db, sailor)
    body = client.post('/api/resume-link/create', json={
        'template_style': 'classic', 'sort_order': 'class',
        'selected_result_ids': ['clubspot:1'],
    }).get_json()
    assert body['success']
    link = ResumeLink.query.filter_by(token=body['token']).one()
    assert (link.template_style, link.sort_order) == ('classic', 'class')

    body = client.post('/api/resume-link/create', json={
        'template_style': 'nope', 'sort_order': 'nope'}).get_json()
    link = ResumeLink.query.filter_by(token=body['token']).one()
    assert (link.template_style, link.sort_order) == ('modern', 'date')
