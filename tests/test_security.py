"""
CSRF on every state-changing request, remember-me cookie flags, and the PDF
export's temp files and rate limits.
"""
import glob
import os
import re
import tempfile
import threading

import pytest

import app as app_module
from models import ManualResult, ProfileClaim, ResumeLink, User
from ratelimit import SlidingWindowLimiter, client_ip
from test_pages import seed_sailor
from test_claims import login, make_user


@pytest.fixture
def csrf_on(app):
    app.config['WTF_CSRF_ENABLED'] = True
    yield
    app.config['WTF_CSRF_ENABLED'] = False


def page_token(client, path='/'):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'<meta name="csrf-token" content="([^"]+)"', html).group(1)


# ---- 10. CSRF --------------------------------------------------------------

def test_release_claim_without_token_is_refused(client, db, csrf_on):
    sailor, _ = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    db.session.add(ProfileClaim(user_id=user.id, sailor_id=sailor.id, is_primary=True))
    db.session.commit()
    login(client, user)
    claim_id = ProfileClaim.query.one().id

    assert client.post(f'/claim-profile/{claim_id}/release').status_code == 400
    assert ProfileClaim.query.count() == 1

    token = page_token(client, '/claim-profile')
    client.post(f'/claim-profile/{claim_id}/release', data={'csrf_token': token})
    assert ProfileClaim.query.count() == 0


def test_delete_result_without_token_is_refused(client, db, csrf_on):
    user = make_user(db, 'jane@example.com')
    from datetime import date
    db.session.add(ManualResult(user_id=user.id, regatta_name='Club Race',
                                regatta_date=date(2026, 1, 1)))
    db.session.commit()
    login(client, user)
    row_id = ManualResult.query.one().id

    assert client.post(f'/account/results/{row_id}/delete').status_code == 400
    assert ManualResult.query.count() == 1

    # The page's own form carries a working token
    html = client.get('/account/results').get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    client.post(f'/account/results/{row_id}/delete', data={'csrf_token': token})
    assert ManualResult.query.count() == 0


def test_admin_revoke_without_token_is_refused(client, db, csrf_on):
    sailor, _ = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    admin = make_user(db, 'admin@example.com', admin=True)
    db.session.add(ProfileClaim(user_id=user.id, sailor_id=sailor.id, is_primary=True))
    db.session.commit()
    login(client, admin)

    claim_id = ProfileClaim.query.one().id
    assert client.post(f'/admin/claims/{claim_id}/revoke').status_code == 400
    assert client.post(f'/admin/claims/{claim_id}/approve').status_code == 400
    assert ProfileClaim.query.count() == 1


def test_resend_verification_without_token_is_refused(client, db, csrf_on):
    user = make_user(db, 'jane@example.com')
    user.email_verified = False
    db.session.commit()
    login(client, user)
    assert client.post('/account/resend-verification').status_code == 400


def test_fetch_endpoints_accept_header_token(client, db, csrf_on):
    sailor, _ = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    db.session.add(ProfileClaim(user_id=user.id, sailor_id=sailor.id, is_primary=True))
    db.session.commit()
    login(client, user)

    assert client.post('/api/resume-link/create', json={}).status_code == 400
    token = page_token(client, '/resume-builder')
    response = client.post('/api/resume-link/create', json={},
                           headers={'X-CSRFToken': token})
    assert response.status_code == 200 and response.get_json()['success']


def test_templates_send_the_token(client, db):
    """Every fetch() POST and the builder preview form pass the token along."""
    root = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'templates')
    for name in ('admin.html', 'resume_builder.html'):
        source = open(os.path.join(root, name)).read()
        assert source.count("method: 'POST'") == source.count('csrfToken()') - (
            1 if name == 'resume_builder.html' else 0), name
    assert "add('csrf_token', csrfToken())" in open(
        os.path.join(root, 'resume_builder.html')).read()


def test_remember_cookie_flags(app):
    assert app.config['REMEMBER_COOKIE_SAMESITE'] == 'Lax'
    assert app.config['REMEMBER_COOKIE_HTTPONLY'] is True
    from config import ProductionConfig
    assert ProductionConfig.REMEMBER_COOKIE_SECURE is True


def test_login_remember_me_cookie_is_samesite(client, db, csrf_on):
    make_user(db, 'jane@example.com')
    html = client.get('/login').get_data(as_text=True)
    token = re.search(r'name="csrf_token" type="hidden" value="([^"]+)"|'
                      r'name="csrf_token" value="([^"]+)"', html)
    token = token.group(1) or token.group(2)
    response = client.post('/login', data={'email': 'jane@example.com', 'password': 'pw',
                                           'remember_me': 'y', 'csrf_token': token})
    cookies = [c for c in response.headers.getlist('Set-Cookie')
               if c.startswith('remember_token=')]
    assert cookies, response.headers.getlist('Set-Cookie')
    assert 'SameSite=Lax' in cookies[0] and 'HttpOnly' in cookies[0]


# ---- 9. PDF export ----------------------------------------------------------

@pytest.fixture
def fake_weasyprint(monkeypatch):
    """WeasyPrint stand-in: returns fixed bytes, records calls."""
    import weasyprint

    calls = []

    class FakeHTML:
        def __init__(self, string=None, base_url=None):
            calls.append(string)

        def write_pdf(self, target=None):
            assert target is None, 'PDF should be rendered in memory'
            return b'%PDF-1.4 fake'

    monkeypatch.setattr(weasyprint, 'HTML', FakeHTML)
    return calls


@pytest.fixture
def fresh_pdf_limits(monkeypatch):
    monkeypatch.setattr(app_module, 'pdf_rate_limiter', SlidingWindowLimiter(3, 600))
    monkeypatch.setattr(app_module, 'pdf_render_slots', threading.BoundedSemaphore(1))


def test_pdf_export_leaves_no_temp_file(client, db, fake_weasyprint, fresh_pdf_limits):
    sailor, _ = seed_sailor(db)
    db.session.add(ResumeLink(sailor_id=sailor.id, token='pdf'))
    db.session.commit()

    before = set(glob.glob(os.path.join(tempfile.gettempdir(), '*.pdf')))
    response = client.get('/api/resume-link/pdf/pdf')     # token 'pdf'
    assert response.status_code == 200
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), '*.pdf')))
    assert after == before


def test_pdf_export_rate_limited_per_caller(client, db, fake_weasyprint, fresh_pdf_limits):
    sailor, _ = seed_sailor(db)
    db.session.add(ResumeLink(sailor_id=sailor.id, token='pdf'))
    db.session.commit()

    for _ in range(3):
        response = client.get('/api/resume-link/pdf/pdf', headers={'X-Forwarded-For': '1.1.1.1'})
        assert response.status_code == 200
        assert response.data == b'%PDF-1.4 fake'
        assert response.mimetype == 'application/pdf'
    blocked = client.get('/api/resume-link/pdf/pdf', headers={'X-Forwarded-For': '1.1.1.1'})
    assert blocked.status_code == 429 and int(blocked.headers['Retry-After']) > 0
    assert len(fake_weasyprint) == 3            # the blocked call rendered nothing

    # A forged left-hand X-Forwarded-For entry does not get a fresh allowance
    forged = client.get('/api/resume-link/pdf/pdf',
                        headers={'X-Forwarded-For': '9.9.9.9, 1.1.1.1'})
    assert forged.status_code == 429

    other = client.get('/api/resume-link/pdf/pdf', headers={'X-Forwarded-For': '2.2.2.2'})
    assert other.status_code == 200


def test_pdf_export_busy_returns_503(client, db, fake_weasyprint, fresh_pdf_limits, app):
    sailor, _ = seed_sailor(db)
    db.session.add(ResumeLink(sailor_id=sailor.id, token='pdf'))
    db.session.commit()

    app.config['PDF_RENDER_WAIT_SECONDS'] = 0
    app_module.pdf_render_slots.acquire()        # a render already in flight
    try:
        response = client.get('/api/resume-link/pdf/pdf')
    finally:
        app_module.pdf_render_slots.release()
        app.config['PDF_RENDER_WAIT_SECONDS'] = 15
    assert response.status_code == 503
    assert fake_weasyprint == []


def test_sliding_window_limiter_expires_hits():
    limiter = SlidingWindowLimiter(2, 10)
    assert limiter.hit('a', now=0) == 0
    assert limiter.hit('a', now=1) == 0
    assert limiter.hit('a', now=2) > 0
    assert limiter.hit('a', now=10.5) == 0      # first hit aged out


def test_client_ip_uses_rightmost_forwarded_entry(app):
    with app.test_request_context(headers={'X-Forwarded-For': 'spoof, 3.3.3.3'},
                                  environ_base={'REMOTE_ADDR': '10.0.0.1'}):
        from flask import request
        assert client_ip(request, 1) == '3.3.3.3'
        assert client_ip(request, 0) == '10.0.0.1'
    with app.test_request_context(environ_base={'REMOTE_ADDR': '10.0.0.1'}):
        from flask import request
        assert client_ip(request, 1) == '10.0.0.1'
