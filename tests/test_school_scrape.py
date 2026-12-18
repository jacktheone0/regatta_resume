"""
The HS/College season scrape as a GitHub Actions job: the CLI entry point,
the orchestration over steps and sources, and the admin buttons that
dispatch the workflow instead of running a thread in the web process.
"""
from datetime import date

import pytest

import scraper_schools
from models import User


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def test_current_season_code():
    assert scraper_schools.current_season(date(2026, 10, 1)) == 'f26'
    assert scraper_schools.current_season(date(2026, 8, 1)) == 'f26'
    assert scraper_schools.current_season(date(2026, 7, 31)) == 's26'
    assert scraper_schools.current_season(date(2027, 2, 1)) == 's27'


@pytest.fixture
def fake_steps(monkeypatch):
    calls = []
    monkeypatch.setattr(scraper_schools, 'scrape_schools_only',
                        lambda source_type: calls.append(('schools', source_type, None)) or 3)
    monkeypatch.setattr(scraper_schools, 'scrape_rosters_for_season',
                        lambda season_code, source_type: calls.append(('rosters', source_type, season_code)) or 40)
    monkeypatch.setattr(scraper_schools, 'scrape_results_for_season',
                        lambda season_code, source_type: calls.append(('results', source_type, season_code)) or 500)
    return calls


def test_run_season_scrape_runs_every_step_for_every_source(fake_steps):
    outcome = scraper_schools.run_season_scrape(source='both', season='F26', step='all', log=lambda m: None)
    assert fake_steps == [
        ('schools', 'hs', None), ('schools', 'college', None),
        ('rosters', 'hs', 'f26'), ('rosters', 'college', 'f26'),
        ('results', 'hs', 'f26'), ('results', 'college', 'f26')]
    assert outcome[('results', 'college')] == 500


def test_run_season_scrape_one_step_one_source(fake_steps):
    scraper_schools.run_season_scrape(source='hs', season='s25', step='rosters', log=lambda m: None)
    assert fake_steps == [('rosters', 'hs', 's25')]


def test_run_season_scrape_defaults_to_current_season(fake_steps, monkeypatch):
    monkeypatch.setattr(scraper_schools, 'current_season', lambda today=None: 'f26')
    scraper_schools.run_season_scrape(source='college', step='results', log=lambda m: None)
    assert fake_steps == [('results', 'college', 'f26')]


def test_run_season_scrape_keeps_going_after_a_failing_source(fake_steps, monkeypatch):
    def boom(source_type):
        if source_type == 'hs':
            raise RuntimeError('site down')
        return 7
    monkeypatch.setattr(scraper_schools, 'scrape_schools_only', boom)
    outcome = scraper_schools.run_season_scrape(source='both', season='f26', step='schools', log=lambda m: None)
    assert outcome[('schools', 'hs')].startswith('error: site down')
    assert outcome[('schools', 'college')] == 7


def test_run_season_scrape_rejects_bad_arguments(fake_steps):
    with pytest.raises(ValueError):
        scraper_schools.run_season_scrape(season='2026')
    with pytest.raises(ValueError):
        scraper_schools.run_season_scrape(season='f26', source='middle-school')
    with pytest.raises(ValueError):
        scraper_schools.run_season_scrape(season='f26', step='teams')
    assert fake_steps == []


# ---------------------------------------------------------------------------
# Step 3 saves as it goes
# ---------------------------------------------------------------------------

def results_frame(names, source='College'):
    import pandas as pd
    return pd.DataFrame([{
        'Sailor_Name': name, 'Regatta': f'Regatta for {name}', 'Result': '3/12',
        'Place': 3, 'Total': 12, 'Position': 'Skipper', 'Division': 'A Div',
        'Source': source, 'Date': 'Oct 10', 'Regatta_Season': 'f26',
        'Regatta_Link': 'https://example.test/r',
    } for name in names])


@pytest.fixture
def five_college_sailors(db, monkeypatch):
    from models import SailorName
    for i in range(5):
        db.session.add(SailorName(name=f'Sailor {i}', name_normalized=f'sailor {i}',
                                  source='college', school='State'))
    db.session.commit()
    monkeypatch.setenv('SCHOOL_RESULTS_BATCH_SIZE', '2')
    monkeypatch.setattr(scraper_schools.time, 'sleep', lambda s: None)


def test_results_are_saved_batch_by_batch(five_college_sailors, monkeypatch):
    from models import CollegeResult
    seen, stored_before_each_batch = [], []

    def fake_scrape(chunk, delay=0.5, save_interval=50):
        stored_before_each_batch.append(CollegeResult.query.count())
        seen.append(list(chunk['Sailor_Name']))
        return results_frame(chunk['Sailor_Name'])

    monkeypatch.setattr(scraper_schools.scraper_v2, 'scrape_batch_sailors', fake_scrape)
    total = scraper_schools.scrape_results_for_season('f26', source_type='college')
    assert [len(batch) for batch in seen] == [2, 2, 1]
    assert stored_before_each_batch == [0, 2, 4]      # each batch was in the DB before the next began
    assert total == 5 and CollegeResult.query.count() == 5


def test_an_interrupted_run_keeps_the_batches_already_saved(five_college_sailors, monkeypatch):
    from models import CollegeResult
    calls = []

    def fake_scrape(chunk, delay=0.5, save_interval=50):
        calls.append(1)
        if len(calls) == 3:
            raise KeyboardInterrupt   # what a cancelled job looks like to the process
        return results_frame(chunk['Sailor_Name'])

    monkeypatch.setattr(scraper_schools.scraper_v2, 'scrape_batch_sailors', fake_scrape)
    with pytest.raises(KeyboardInterrupt):
        scraper_schools.scrape_results_for_season('f26', source_type='college')
    assert CollegeResult.query.count() == 4


def test_a_failing_batch_does_not_cost_the_others(five_college_sailors, monkeypatch):
    from models import CollegeResult
    calls = []

    def fake_scrape(chunk, delay=0.5, save_interval=50):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('site hiccup')
        return results_frame(chunk['Sailor_Name'])

    monkeypatch.setattr(scraper_schools.scraper_v2, 'scrape_batch_sailors', fake_scrape)
    with pytest.raises(RuntimeError, match='1 of 3 result batches failed'):
        scraper_schools.scrape_results_for_season('f26', source_type='college')
    assert len(calls) == 3
    assert CollegeResult.query.count() == 3


def test_rescraping_adds_no_duplicates(five_college_sailors, monkeypatch):
    from models import CollegeResult
    monkeypatch.setattr(scraper_schools.scraper_v2, 'scrape_batch_sailors',
                        lambda chunk, delay=0.5, save_interval=50: results_frame(chunk['Sailor_Name']))
    scraper_schools.scrape_results_for_season('f26', source_type='college')
    scraper_schools.scrape_results_for_season('f26', source_type='college')
    assert CollegeResult.query.count() == 5


def edition(season, date_text, place, name='Sailor 0'):
    import pandas as pd
    return pd.DataFrame([{
        'Sailor_Name': name, 'Regatta': 'Fall Championship', 'Result': f'{place}/12',
        'Place': place, 'Total': 12, 'Position': 'Skipper', 'Division': 'A Div',
        'Source': 'College', 'Date': date_text, 'Regatta_Season': season,
        'Regatta_Link': f'https://example.test/{season}/fall-championship/',
    }])


def test_the_same_regatta_name_in_two_seasons_is_two_results(five_college_sailors):
    import pandas as pd
    from models import CollegeResult
    both = pd.concat([edition('f25', 'Oct 11', 3), edition('f26', 'Oct 10', 7)], ignore_index=True)
    assert scraper_schools.store_results_in_db(both, 'college') == (2, 0)
    rows = CollegeResult.query.order_by(CollegeResult.regatta_date).all()
    assert [(r.regatta_date, r.place) for r in rows] == [
        (date(2025, 10, 11), '3/12'), (date(2026, 10, 10), '7/12')]

    # Stored in an earlier run, the older edition must not swallow the new one either
    scraper_schools.store_results_in_db(edition('f24', 'Oct 12', 5), 'college')
    assert CollegeResult.query.count() == 3

    # ... and reading all of them again adds nothing
    scraper_schools.store_results_in_db(both, 'college')
    assert CollegeResult.query.count() == 3


def test_a_legacy_row_without_link_or_date_is_backfilled_not_duplicated(five_college_sailors, db):
    from models import CollegeResult, SailorName
    sailor = SailorName.query.filter_by(name_normalized='sailor 0').one()
    db.session.add(CollegeResult(sailor_name_id=sailor.id, regatta_name='Fall Championship',
                                 place='7/12', place_numeric=7, total_boats=12))
    db.session.commit()
    assert scraper_schools.store_results_in_db(edition('f26', 'Oct 10', 7), 'college') == (0, 1)
    row = CollegeResult.query.one()
    assert row.regatta_date == date(2026, 10, 10)
    assert row.regatta_link.endswith('/f26/fall-championship/')


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_runs_and_reports(runner, fake_steps):
    result = runner.invoke(args=['scrape-schools', '--source', 'hs', '--season', 'f26', '--step', 'rosters'])
    assert result.exit_code == 0, result.output
    assert 'rosters  hs       -> 40' in result.output
    assert 'Season scrape complete.' in result.output


def test_cli_fails_when_a_step_fails(runner, fake_steps, monkeypatch):
    monkeypatch.setattr(scraper_schools, 'scrape_results_for_season',
                        lambda season_code, source_type: (_ for _ in ()).throw(RuntimeError('nope')))
    result = runner.invoke(args=['scrape-schools', '--source', 'hs', '--season', 'f26', '--step', 'results'])
    assert result.exit_code != 0
    assert 'error: nope' in result.output


def test_cli_rejects_unknown_step(runner, fake_steps):
    result = runner.invoke(args=['scrape-schools', '--step', 'teams'])
    assert result.exit_code != 0
    assert fake_steps == []


# ---------------------------------------------------------------------------
# Admin buttons dispatch the workflow
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body or {}
        self.text = str(body or '')

    def json(self):
        return self._body


@pytest.fixture
def admin_client(app, client, db):
    user = User(email='admin@example.com', role='sailor', is_admin=True, email_verified=True)
    user.set_password('password123')
    db.session.add(user)
    db.session.commit()
    login = client.post('/login', data={'email': 'admin@example.com', 'password': 'password123'},
                        follow_redirects=True)
    assert login.status_code == 200
    return client


@pytest.fixture
def github(monkeypatch, app):
    """Capture the dispatch request instead of calling GitHub"""
    sent = {}
    monkeypatch.setitem(app.config, 'GITHUB_WORKFLOW_TOKEN', 'token-for-tests')
    # GitHub's own runners export GITHUB_WORKFLOW_REF / GITHUB_REPOSITORY,
    # which config.py would otherwise pick up when the suite runs in CI
    monkeypatch.setitem(app.config, 'GITHUB_WORKFLOW_REF', 'main')
    monkeypatch.setitem(app.config, 'GITHUB_REPO', 'jacktheone0/regatta_resume')

    def fake_post(url, headers=None, json=None, timeout=None):
        sent['url'] = url
        sent['json'] = json
        sent['auth'] = headers.get('Authorization')
        return FakeResponse(sent.get('status', 204))

    import app as app_module
    monkeypatch.setattr(app_module.requests, 'post', fake_post)
    return sent


def test_results_button_dispatches_workflow_with_inputs(admin_client, github):
    page = admin_client.post('/api/scraper/scrape-results', json={'season': 'F26', 'source': 'college'})
    assert page.status_code == 200, page.get_json()
    data = page.get_json()
    assert data['success'] and 'GitHub Actions' in data['message']
    assert data['actions_url'].endswith('/actions/workflows/scrape_schools.yml')
    assert github['url'].endswith('/actions/workflows/scrape_schools.yml/dispatches')
    assert github['json'] == {'ref': 'main', 'inputs': {'source': 'college', 'step': 'results', 'season': 'f26'}}
    assert github['auth'] == 'Bearer token-for-tests'


def test_schools_button_needs_no_season(admin_client, github):
    page = admin_client.post('/api/scraper/scrape-schools', json={'source': 'hs'})
    assert page.status_code == 200
    assert github['json']['inputs'] == {'source': 'hs', 'step': 'schools'}


def test_rosters_button_rejects_bad_season(admin_client, github):
    page = admin_client.post('/api/scraper/scrape-rosters', json={'season': '2026', 'source': 'hs'})
    assert page.status_code == 400
    assert 'url' not in github


def test_clubspot_button_still_dispatches_its_own_workflow(admin_client, github):
    page = admin_client.post('/api/scraper/run')
    assert page.status_code == 200
    assert github['url'].endswith('/actions/workflows/scrape.yml/dispatches')
    assert github['json'] == {'ref': 'main'}


def test_missing_token_explains_and_links(admin_client, github, monkeypatch, app):
    monkeypatch.setitem(app.config, 'GITHUB_WORKFLOW_TOKEN', None)
    page = admin_client.post('/api/scraper/scrape-rosters', json={'season': 'f26', 'source': 'hs'})
    assert page.status_code == 503
    assert 'GITHUB_WORKFLOW_TOKEN' in page.get_json()['error']
    assert page.get_json()['actions_url']


def test_github_refusal_is_reported(admin_client, github):
    github['status'] = 422
    page = admin_client.post('/api/scraper/scrape-rosters', json={'season': 'f26', 'source': 'hs'})
    assert page.status_code == 502
    assert 'HTTP 422' in page.get_json()['error']


def test_scrape_routes_need_an_admin(client, db, github):
    assert client.post('/api/scraper/scrape-results', json={'season': 'f26'}).status_code in (302, 401)
    user = User(email='sailor@example.com', role='sailor', is_admin=False, email_verified=True)
    user.set_password('password123')
    db.session.add(user)
    db.session.commit()
    client.post('/login', data={'email': 'sailor@example.com', 'password': 'password123'})
    assert client.post('/api/scraper/scrape-results', json={'season': 'f26'}).status_code == 403
    assert 'url' not in github
