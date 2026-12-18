"""
Two ways a visitor's text could act on someone else's browser: a name inside
a confirm() dialog, and the ?next= address the login page redirects to.
"""
import re

import pytest

from models import ManualResult, ProfileClaim, Sailor, User

EVIL = "x');alert(document.cookie);//"


@pytest.fixture
def admin_client(client, db):
    user = User(email='admin@example.com', role='sailor', is_admin=True, email_verified=True)
    user.set_password('password123')
    db.session.add(user)
    db.session.commit()
    login = client.post('/login', data={'email': 'admin@example.com', 'password': 'password123'})
    assert login.status_code == 302
    return client


def handlers(html):
    """Every inline onsubmit handler, as the browser sees it after decoding entities"""
    from html import unescape
    return [unescape(code) for code in re.findall(r'onsubmit="([^"]*)"', html)]


def assert_name_is_data_not_script(html):
    found = handlers(html)
    assert found, 'expected a confirm dialog on the page'
    for code in found:
        assert code == 'return confirm(this.dataset.confirm);'
    assert 'alert(document.cookie)' in html          # still shown, as text
    assert "x&#39;);alert(document.cookie);//" in html   # ... and escaped


def test_claim_names_cannot_run_script_in_confirm_dialogs(admin_client, db):
    sailor = Sailor(name=EVIL, name_normalized=EVIL.lower())
    db.session.add(sailor)
    db.session.flush()
    user = User.query.one()
    db.session.add(ProfileClaim(user_id=user.id, sailor_id=sailor.id, status='approved'))
    db.session.commit()

    assert_name_is_data_not_script(admin_client.get('/claim-profile').get_data(as_text=True))
    assert_name_is_data_not_script(admin_client.get('/admin/claims').get_data(as_text=True))


def test_manual_result_name_cannot_run_script_in_confirm_dialog(admin_client, db):
    db.session.add(ManualResult(user_id=User.query.one().id, regatta_name=EVIL))
    db.session.commit()
    assert_name_is_data_not_script(admin_client.get('/account/results').get_data(as_text=True))


def make_user(db):
    user = User(email='jane@example.com', role='sailor', email_verified=True)
    user.set_password('password123')
    db.session.add(user)
    db.session.commit()


def login_to(client, target):
    return client.post('/login', query_string={'next': target},
                       data={'email': 'jane@example.com', 'password': 'password123'})


@pytest.mark.parametrize('target', [
    'https://evil.example/phish',
    '//evil.example/phish',
    '/\\evil.example/phish',
    '\\\\evil.example',
    '/\t/evil.example',
    'javascript:alert(1)',
    'evil.example',
    '///evil.example',
])
def test_login_does_not_redirect_off_site(client, db, target):
    make_user(db)
    response = login_to(client, target)
    assert response.status_code == 302
    assert response.headers['Location'] == '/'


@pytest.mark.parametrize('target', ['/account/results', '/claim-profile?q=jane+doe'])
def test_login_still_returns_to_the_page_asked_for(client, db, target):
    make_user(db)
    response = login_to(client, target)
    assert response.status_code == 302
    assert response.headers['Location'] == target
