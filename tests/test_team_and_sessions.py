"""Remembered sessions, invites, member management."""
from datetime import timedelta

import pytest

from config.settings import get_settings
from db import session_scope
from db.models import Invitation, User, UserSession, utcnow
from services import accounts, invitations, sessions
from services.accounts import AccountError


@pytest.fixture(autouse=True)
def _unlimited_seats(request):
    """These tests are about invites/permissions, not seat counts (see test_sprint5.py)."""
    if "org_user" in request.fixturenames:
        from db.models import Organization
        org_user = request.getfixturevalue("org_user")
        with session_scope() as s:
            s.get(Organization, org_user.org_id).plan = "team"


# ── Sessions ──────────────────────────────────────────────────────────────────

def test_session_round_trip_and_revoke(org_user):
    token = sessions.create(org_user.user_id, org_user.org_id)
    u = sessions.resolve(token)
    assert (u.user_id, u.org_id, u.email) == (org_user.user_id, org_user.org_id, org_user.email)
    sessions.revoke(token)
    assert sessions.resolve(token) is None


def test_only_hash_is_stored(org_user):
    token = sessions.create(org_user.user_id, org_user.org_id)
    with session_scope() as s:
        stored = s.query(UserSession.token_hash).scalar()
    assert token not in stored and len(stored) == 64


def test_expired_and_garbage_tokens_rejected(org_user):
    token = sessions.create(org_user.user_id, org_user.org_id)
    with session_scope() as s:
        s.query(UserSession).update({UserSession.expires_at: utcnow() - timedelta(seconds=1)})
    assert sessions.resolve(token) is None
    assert sessions.resolve(None) is None
    assert sessions.resolve("not-a-real-token") is None
    assert sessions.resolve("x" * 500) is None


def test_revoke_all(org_user):
    t1 = sessions.create(org_user.user_id, org_user.org_id)
    t2 = sessions.create(org_user.user_id, org_user.org_id)
    sessions.revoke_all(org_user.user_id)
    assert sessions.resolve(t1) is None and sessions.resolve(t2) is None


# ── Invitations ───────────────────────────────────────────────────────────────

def _invite(org_user, **kw):
    return invitations.create(org_user.org_id, org_user.user_id, "owner", **kw)


def test_invite_accept_creates_member(org_user):
    token = _invite(org_user, role="admin")
    info = invitations.lookup(token)
    assert info == {"org_name": "Pune Route Dev", "role": "admin", "email": None}
    u = invitations.accept(token, "new@example.com", "New Person", "long-enough-pw")
    assert (u.org_id, u.role) == (org_user.org_id, "admin")
    assert accounts.authenticate("new@example.com", "long-enough-pw").org_id == org_user.org_id
    assert invitations.lookup(token) is None  # single use
    with pytest.raises(AccountError, match="invalid, expired or already used"):
        invitations.accept(token, "other@example.com", "Other", "long-enough-pw")


def test_invite_works_when_signup_closed(org_user, monkeypatch):
    monkeypatch.setenv("AEROVIA_ALLOW_SIGNUP", "false")
    get_settings.cache_clear()
    token = _invite(org_user)
    assert invitations.accept(token, "late@example.com", "Late", "long-enough-pw").role == "member"


def test_invite_locked_to_email(org_user):
    token = _invite(org_user, email="Pat@Example.com")
    with pytest.raises(AccountError, match="different email"):
        invitations.accept(token, "someone@example.com", "S", "long-enough-pw")
    assert invitations.accept(token, "pat@example.com", "Pat", "long-enough-pw").email == "pat@example.com"


def test_invite_rejects_existing_account(org_user):
    with pytest.raises(AccountError, match="already has an AeroVia account"):
        _invite(org_user, email="owner@example.com")
    token = _invite(org_user)
    with pytest.raises(AccountError, match="already exists"):
        invitations.accept(token, "owner@example.com", "Dup", "long-enough-pw")


def test_invite_expiry_and_revoke(org_user):
    token = _invite(org_user)
    with session_scope() as s:
        s.query(Invitation).update({Invitation.expires_at: utcnow() - timedelta(seconds=1)})
    assert invitations.lookup(token) is None
    assert invitations.list_pending(org_user.org_id) == []

    token2 = _invite(org_user)
    inv_id = invitations.list_pending(org_user.org_id)[0]["id"]
    invitations.revoke(org_user.org_id, inv_id, "admin")
    assert invitations.lookup(token2) is None


@pytest.mark.parametrize("actor,role,ok", [
    ("owner", "admin", True), ("owner", "member", True),
    ("admin", "member", True), ("admin", "admin", False),
    ("member", "member", False), ("owner", "owner", False),
])
def test_invite_permissions(org_user, actor, role, ok):
    if ok:
        assert invitations.create(org_user.org_id, org_user.user_id, actor, role)
    else:
        with pytest.raises(AccountError):
            invitations.create(org_user.org_id, org_user.user_id, actor, role)


def test_invites_are_per_organisation(org_user):
    other = accounts.register("o@example.com", "O", "long-enough-pw", "Other Org")
    _invite(org_user)
    assert invitations.list_pending(other.org_id) == []
    inv_id = invitations.list_pending(org_user.org_id)[0]["id"]
    invitations.revoke(other.org_id, inv_id, "owner")  # wrong org: no effect
    assert len(invitations.list_pending(org_user.org_id)) == 1


# ── Members ───────────────────────────────────────────────────────────────────

def _member(org_user, email, role="member"):
    return invitations.accept(_invite(org_user, role=role), email, email.split("@")[0], "long-enough-pw")


def test_owner_removes_member_and_their_sessions(org_user):
    m = _member(org_user, "m@example.com")
    token = sessions.create(m.user_id, m.org_id)
    accounts.remove_member(org_user.org_id, org_user.user_id, "owner", m.user_id)
    assert sessions.resolve(token) is None
    assert accounts.refresh(m.user_id, m.org_id) is None
    with session_scope() as s:
        assert s.get(User, m.user_id) is None  # belonged nowhere else


@pytest.mark.parametrize("actor_role,target_role,ok", [
    ("owner", "admin", True), ("owner", "member", True),
    ("admin", "member", True), ("admin", "admin", False), ("member", "member", False),
])
def test_remove_permissions(org_user, actor_role, target_role, ok):
    target = _member(org_user, "t@example.com", target_role)
    actor = _member(org_user, "a@example.com", actor_role) if actor_role != "owner" else org_user
    if ok:
        accounts.remove_member(org_user.org_id, actor.user_id, actor_role, target.user_id)
    else:
        with pytest.raises(AccountError, match="permission"):
            accounts.remove_member(org_user.org_id, actor.user_id, actor_role, target.user_id)


def test_cannot_remove_self_or_owner(org_user):
    admin = _member(org_user, "ad@example.com", "admin")
    with pytest.raises(AccountError, match="yourself"):
        accounts.remove_member(org_user.org_id, org_user.user_id, "owner", org_user.user_id)
    with pytest.raises(AccountError, match="permission"):
        accounts.remove_member(org_user.org_id, admin.user_id, "admin", org_user.user_id)


def test_leave_org(org_user):
    m = _member(org_user, "leaver@example.com")
    accounts.leave_org(org_user.org_id, m.user_id, "member")
    assert accounts.refresh(m.user_id, m.org_id) is None
    with pytest.raises(AccountError, match="Owners can't leave"):
        accounts.leave_org(org_user.org_id, org_user.user_id, "owner")
