"""
Claims: admin approval before a claim counts, released or revoked claims
leaving shared resumes, and profiles linked only through claims rather than
by a matching name.
"""
from datetime import date

from models import (HSResult, ProfileClaim, ResumeLink, Result, Sailor, SailorName,
                    User)
import stats
from test_pages import seed_sailor


def make_user(db, email, admin=False, **kw):
    user = User(email=email, full_name=kw.pop('full_name', None),
                email_verified=True, is_admin=admin, **kw)
    user.set_password('pw')
    db.session.add(user)
    db.session.commit()
    return user


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)


# ---- 7. claims wait for an admin --------------------------------------------

def test_new_claim_is_pending_and_holds_the_profile(client, db):
    sailor, _ = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    login(client, user)

    page = client.post('/claim-profile', data={'sailor_id': sailor.id},
                       follow_redirects=True)
    assert 'waiting for review' in page.get_data(as_text=True)

    claim = ProfileClaim.query.one()
    assert claim.status == 'pending'
    assert not claim.is_primary
    assert db.session.get(Sailor, sailor.id).is_claimed     # nobody else can queue one
    assert not user.has_claim                               # nothing counts yet
    assert user.sailor_id is None

    # The builder stays closed until approval, and says why
    page = client.get('/resume-builder', follow_redirects=True)
    assert 'waiting for review' in page.get_data(as_text=True)


def test_admin_approves_pending_claim(client, db):
    sailor, name = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    admin = make_user(db, 'admin@example.com', admin=True)
    db.session.add_all([
        ProfileClaim(user_id=user.id, sailor_id=sailor.id, status='pending'),
        ProfileClaim(user_id=user.id, sailor_name_id=name.id, status='pending'),
    ])
    db.session.commit()
    first, second = ProfileClaim.query.order_by(ProfileClaim.id).all()

    login(client, admin)
    listing = client.get('/admin/claims').get_data(as_text=True)
    assert 'Approve' in listing and 'Pending' in listing

    client.post(f'/admin/claims/{first.id}/approve')
    client.post(f'/admin/claims/{second.id}/approve')

    db.session.expire_all()
    first, second = ProfileClaim.query.order_by(ProfileClaim.id).all()
    assert first.status == second.status == 'approved'
    assert first.decided_by_user_id == admin.id
    assert first.is_primary and not second.is_primary     # one primary only
    user = db.session.get(User, user.id)
    assert user.sailor_id == sailor.id
    assert db.session.get(SailorName, name.id).user_id == user.id
    assert user.full_name == 'Jane Doe'


def test_non_admin_cannot_approve(client, db):
    sailor, _ = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    db.session.add(ProfileClaim(user_id=user.id, sailor_id=sailor.id, status='pending'))
    db.session.commit()
    login(client, user)

    response = client.post(f'/admin/claims/{ProfileClaim.query.one().id}/approve')
    assert response.status_code in (302, 403)
    assert ProfileClaim.query.one().status == 'pending'


def test_admin_reject_frees_profile(client, db):
    sailor, _ = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    admin = make_user(db, 'admin@example.com', admin=True)
    sailor.is_claimed = True
    db.session.add(ProfileClaim(user_id=user.id, sailor_id=sailor.id, status='pending'))
    db.session.commit()

    login(client, admin)
    page = client.post(f'/admin/claims/{ProfileClaim.query.one().id}/revoke',
                       follow_redirects=True)
    assert 'Rejected the claim' in page.get_data(as_text=True)
    assert ProfileClaim.query.count() == 0
    assert not db.session.get(Sailor, sailor.id).is_claimed


def test_approval_can_be_switched_off(client, db, app):
    sailor, _ = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    login(client, user)
    app.config['REQUIRE_CLAIM_APPROVAL'] = False
    try:
        client.post('/claim-profile', data={'sailor_id': sailor.id})
    finally:
        app.config['REQUIRE_CLAIM_APPROVAL'] = True
    claim = ProfileClaim.query.one()
    assert claim.status == 'approved' and claim.is_primary


# ---- 6. released / revoked claims leave shared resumes --------------------------

def _owned_link(db, user, sailor, name):
    hs = HSResult.query.filter_by(sailor_name_id=name.id).first()
    result = Result.query.filter_by(sailor_id=sailor.id).first()
    db.session.add_all([
        ProfileClaim(user_id=user.id, sailor_id=sailor.id, is_primary=True),
        ProfileClaim(user_id=user.id, sailor_name_id=name.id),
    ])
    link = ResumeLink(user_id=user.id, sailor_id=sailor.id, token='shared',
                      selected_result_ids=[f'clubspot:{result.id}', f'hs:{hs.id}'])
    db.session.add(link)
    db.session.commit()


def test_released_claim_drops_off_shared_resume(client, db):
    sailor, name = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    _owned_link(db, user, sailor, name)
    login(client, user)

    html = client.get('/resume/shared').get_data(as_text=True)
    assert 'Spring Open' in html and 'HS Invite' in html

    claim = ProfileClaim.query.filter_by(sailor_name_id=name.id).one()
    client.post(f'/claim-profile/{claim.id}/release')
    db.session.expire_all()      # the test shares the app's session

    html = client.get('/resume/shared').get_data(as_text=True)
    assert 'Spring Open' in html
    assert 'HS Invite' not in html


def test_revoked_claim_drops_off_shared_resume(client, db):
    sailor, name = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    admin = make_user(db, 'admin@example.com', admin=True)
    _owned_link(db, user, sailor, name)

    login(client, admin)
    claim = ProfileClaim.query.filter_by(sailor_id=sailor.id).one()
    client.post(f'/admin/claims/{claim.id}/revoke')
    db.session.expire_all()

    html = client.get('/resume/shared').get_data(as_text=True)
    assert 'Spring Open' not in html
    assert 'HS Invite' in html
    # The remaining claim took over as primary
    assert ProfileClaim.query.one().is_primary


def test_pending_claim_results_stay_off_shared_resume(client, db):
    sailor, name = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    _owned_link(db, user, sailor, name)
    claim = ProfileClaim.query.filter_by(sailor_name_id=name.id).one()
    claim.status = 'pending'
    db.session.commit()

    html = client.get('/resume/shared').get_data(as_text=True)
    assert 'Spring Open' in html and 'HS Invite' not in html


def test_legacy_link_keeps_its_own_sailor_only(client, db):
    sailor, name = seed_sailor(db)
    other = Sailor(name='Other', name_normalized='other')
    db.session.add(other)
    db.session.commit()
    mine = Result.query.filter_by(sailor_id=sailor.id).first()
    db.session.add(Result(sailor_id=other.id, regatta_id=mine.regatta_id, placement=9,
                          fleet_size=18, division='Z', role='skipper', boat_type='Opti'))
    db.session.commit()
    theirs = Result.query.filter_by(sailor_id=other.id).one()
    db.session.add(ResumeLink(sailor_id=sailor.id, token='legacy',
                              selected_result_ids=[f'clubspot:{mine.id}',
                                                   f'clubspot:{theirs.id}']))
    db.session.commit()

    html = client.get('/resume/legacy').get_data(as_text=True)
    assert 'Opti' not in html


# ---- 8. same-name sailors are not merged ----------------------------------

def test_profile_does_not_pull_in_same_name_school_records(client, db):
    sailor, _ = seed_sailor(db)        # ClubSpot Jane Doe and HS/College Jane Doe
    html = client.get(f'/sailor/{sailor.id}').get_data(as_text=True)
    assert 'Spring Open' in html
    assert 'HS Invite' not in html and 'College Open' not in html
    assert stats.linked_sailor_name_ids(sailor) == []
    assert all(e['source'] == 'clubspot' for e in stats.entries_for_sailor(sailor))


def test_claims_link_school_records_to_clubspot_profile(client, db):
    sailor, name = seed_sailor(db)
    user = make_user(db, 'jane@example.com')
    db.session.add_all([
        ProfileClaim(user_id=user.id, sailor_id=sailor.id, is_primary=True),
        ProfileClaim(user_id=user.id, sailor_name_id=name.id),
    ])
    db.session.commit()

    assert stats.linked_sailor_name_ids(sailor) == [name.id]
    html = client.get(f'/sailor/{sailor.id}').get_data(as_text=True)
    assert 'HS Invite' in html and 'College Open' in html


def test_claim_on_a_different_name_links_it_too(db):
    """A sailor listed under a nickname on TechScore is still the same person."""
    sailor, _ = seed_sailor(db)
    nick = SailorName(name='Janie Doe', name_normalized='janie doe', source='hs')
    db.session.add(nick)
    db.session.flush()
    db.session.add(HSResult(sailor_name_id=nick.id, regatta_name='Nickname Bowl',
                            regatta_date=date(2025, 5, 1), place='1/10',
                            place_numeric=1, total_boats=10))
    user = make_user(db, 'jane@example.com')
    db.session.add_all([
        ProfileClaim(user_id=user.id, sailor_id=sailor.id, is_primary=True),
        ProfileClaim(user_id=user.id, sailor_name_id=nick.id),
    ])
    db.session.commit()

    names = {e['regatta'] for e in stats.entries_for_sailor(sailor)}
    assert 'Nickname Bowl' in names and 'HS Invite' not in names
