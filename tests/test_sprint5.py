"""Seat limits, email, password reset/verification/change, plan switch at period end."""
import re
from datetime import timedelta

import pytest

from config.settings import get_settings
from db import session_scope
from db.models import EmailToken, Organization, Subscription, User, utcnow
from services import accounts, billing, email, invitations, passwords, sessions
from services.accounts import AccountError
from tests.test_billing import PLAN_PRO, PLAN_TEAM, billing_env  # noqa: F401
from tests.test_billing_sprint4 import _active_pro

BASE = "https://app.example.test"


def _last_link(kind: str) -> str:
    text = email.console_outbox[-1]["text"]
    return re.search(rf"\?{kind}=([\w-]+)", text).group(1)


def _set_plan(org_id, plan):
    with session_scope() as s:
        s.get(Organization, org_id).plan = plan


# ── Seats ─────────────────────────────────────────────────────────────────────

def test_free_plan_has_one_seat(org_user):
    info = invitations.seats(org_user.org_id)
    assert (info["members"], info["limit"]) == (1, 1)
    with pytest.raises(AccountError, match="1 seat"):
        invitations.create(org_user.org_id, org_user.user_id, "owner")


def test_pro_has_five_seats_counting_pending_invites(org_user):
    _set_plan(org_user.org_id, "pro")
    for _ in range(4):
        invitations.create(org_user.org_id, org_user.user_id, "owner")
    with pytest.raises(AccountError, match="5 seat"):
        invitations.create(org_user.org_id, org_user.user_id, "owner")
    # Revoking an invite frees its seat.
    invitations.revoke(org_user.org_id, invitations.list_pending(org_user.org_id)[0]["id"], "owner")
    invitations.create(org_user.org_id, org_user.user_id, "owner")


def test_team_is_unlimited(org_user):
    _set_plan(org_user.org_id, "team")
    for _ in range(8):
        invitations.create(org_user.org_id, org_user.user_id, "owner")
    assert invitations.seats(org_user.org_id)["limit"] is None


def test_joining_blocked_if_plan_dropped(org_user):
    _set_plan(org_user.org_id, "pro")
    token = invitations.create(org_user.org_id, org_user.user_id, "owner")
    _set_plan(org_user.org_id, "free")  # e.g. trial or subscription ended
    with pytest.raises(AccountError, match="no free seats"):
        invitations.accept(token, "late@example.com", "Late", "long-enough-pw")
    _set_plan(org_user.org_id, "pro")
    assert invitations.accept(token, "late@example.com", "Late", "long-enough-pw").role == "member"


def test_existing_members_kept_when_plan_drops(org_user):
    _set_plan(org_user.org_id, "pro")
    invitations.accept(invitations.create(org_user.org_id, org_user.user_id, "owner"),
                       "m@example.com", "M", "long-enough-pw")
    _set_plan(org_user.org_id, "free")
    assert len(accounts.list_members(org_user.org_id)) == 2


# ── Email backend ─────────────────────────────────────────────────────────────

def test_console_backend_in_development(db):
    assert email.send("a@example.com", "Hi", "Body") is None
    assert email.console_outbox[-1]["subject"] == "Hi"


def test_no_key_outside_development_refuses(db, monkeypatch):
    monkeypatch.setenv("AEROVIA_ENV", "staging")
    get_settings.cache_clear()
    with pytest.raises(email.EmailNotConfigured):
        email.send("a@example.com", "Hi", "Body")


def test_resend_request_shape(db, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_123")
    monkeypatch.setenv("EMAIL_FROM", "AeroVia <no-reply@mail.example.test>")
    get_settings.cache_clear()
    calls = []

    class R:
        status_code = 200
        def json(self):
            return {"id": "msg_1"}

    monkeypatch.setattr(email.requests, "post", lambda url, **kw: calls.append((url, kw)) or R())
    assert email.send("a@example.com", "Subject", "Line 1\n\nLine 2", idempotency_key="k1") == "msg_1"
    url, kw = calls[0]
    assert url == "https://api.resend.com/emails"
    assert kw["headers"]["Authorization"] == "Bearer re_test_123"
    assert kw["headers"]["Idempotency-Key"] == "k1"
    assert kw["json"]["from"] == "AeroVia <no-reply@mail.example.test>"
    assert kw["json"]["to"] == ["a@example.com"] and "<p>Line 1</p><p>Line 2</p>" in kw["json"]["html"]


@pytest.mark.parametrize("status,msg", [(429, "Too many"), (403, "couldn't be sent")])
def test_resend_errors(db, monkeypatch, status, msg):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_123")
    get_settings.cache_clear()

    class R:
        status_code = status
        text = "err"

    monkeypatch.setattr(email.requests, "post", lambda url, **kw: R())
    with pytest.raises(email.EmailError, match=msg):
        email.send("a@example.com", "S", "T")


# ── Password reset ────────────────────────────────────────────────────────────

def test_reset_flow_signs_out_everywhere(org_user):
    old_session = sessions.create(org_user.user_id, org_user.org_id)
    passwords.request_reset("Owner@Example.com", BASE)
    token = _last_link("reset")
    assert BASE in email.console_outbox[-1]["text"]
    assert passwords.reset_email_for(token) == "owner@example.com"
    passwords.reset_password(token, "brand-new-pass-9")
    assert accounts.authenticate("owner@example.com", "brand-new-pass-9").user_id == org_user.user_id
    with pytest.raises(AccountError):
        accounts.authenticate("owner@example.com", "correct-horse-1")
    assert sessions.resolve(old_session) is None
    assert passwords.is_verified(org_user.user_id)  # proved inbox access
    with pytest.raises(AccountError, match="invalid, expired or already used"):
        passwords.reset_password(token, "another-pass-99")


def test_reset_unknown_email_is_silent(db):
    passwords.request_reset("nobody@example.com", BASE)  # no error, no email
    assert email.console_outbox == []


def test_reset_rate_limited(org_user):
    for _ in range(passwords.MAX_EMAILS_PER_HOUR + 2):
        passwords.request_reset("owner@example.com", BASE)
    assert len(email.console_outbox) == passwords.MAX_EMAILS_PER_HOUR


def test_reset_link_expires(org_user):
    passwords.request_reset("owner@example.com", BASE)
    token = _last_link("reset")
    with session_scope() as s:
        s.query(EmailToken).update({EmailToken.expires_at: utcnow() - timedelta(seconds=1)})
    assert passwords.reset_email_for(token) is None


def test_reset_clears_lockout(org_user):
    for _ in range(accounts.MAX_FAILED_LOGINS):
        with pytest.raises(AccountError):
            accounts.authenticate("owner@example.com", "wrong-password")
    passwords.request_reset("owner@example.com", BASE)
    passwords.reset_password(_last_link("reset"), "brand-new-pass-9")
    assert accounts.authenticate("owner@example.com", "brand-new-pass-9")


def test_reset_needs_email_configured(org_user, monkeypatch):
    monkeypatch.setenv("AEROVIA_ENV", "staging")
    get_settings.cache_clear()
    with pytest.raises(email.EmailNotConfigured):
        passwords.request_reset("owner@example.com", BASE)


# ── Verification and password change ─────────────────────────────────────────

def test_verification_flow(org_user):
    assert not passwords.is_verified(org_user.user_id)
    assert passwords.send_verification(org_user.user_id, BASE)
    token = _last_link("verify")
    assert passwords.verify(token) == "owner@example.com"
    assert passwords.is_verified(org_user.user_id)
    assert passwords.verify(token) is None  # single use
    assert passwords.send_verification(org_user.user_id, BASE) is False  # already verified


def test_tokens_are_purpose_bound(org_user):
    passwords.send_verification(org_user.user_id, BASE)
    assert passwords.reset_email_for(_last_link("verify")) is None


def test_change_password_keeps_current_session(org_user):
    keep = sessions.create(org_user.user_id, org_user.org_id)
    other = sessions.create(org_user.user_id, org_user.org_id)
    with pytest.raises(AccountError, match="current password is incorrect"):
        passwords.change_password(org_user.user_id, "wrong", "brand-new-pass-9", keep)
    passwords.change_password(org_user.user_id, "correct-horse-1", "brand-new-pass-9", keep)
    assert sessions.resolve(keep) is not None and sessions.resolve(other) is None


# ── Plan switch at period end ─────────────────────────────────────────────────

def test_switch_creates_future_subscription_without_access(org_user, billing_env):
    _active_pro(org_user, billing_env)  # period ends 2030-01-01
    url = billing.switch_plan(org_user.org_id, org_user.user_id, "team")
    assert url.startswith("https://rzp.io/i/")
    sent = billing_env.created[-1]
    assert sent["plan_id"] == PLAN_TEAM and sent["start_at"] == 1893456000
    assert sent["notes"]["replaces"] == "sub_TEST0001" and sent["notes"]["env"] == "development"
    s = billing.summary(org_user.org_id)
    assert s.plan_key == "pro" and s.switch.plan_key == "team" and s.switch.status == "created"
    # Customer authorises: still Pro until the start date; old sub set to end at cycle end.
    billing_env.set("sub_TEST0002", status="authenticated")
    billing.sync_org(org_user.org_id)
    assert billing_env.cancelled == [("sub_TEST0001", True)]
    s = billing.summary(org_user.org_id)
    assert s.plan_key == "pro" and s.switch.status == "authenticated"
    assert s.subscription.cancel_at_period_end


def test_switch_takes_effect_at_start(org_user, billing_env):
    _active_pro(org_user, billing_env)
    billing.switch_plan(org_user.org_id, org_user.user_id, "team")
    billing_env.set("sub_TEST0002", status="authenticated")
    billing.sync_org(org_user.org_id)
    # Period ends: Razorpay cancels the old one and activates the new one.
    with session_scope() as s:
        s.query(Subscription).filter_by(provider_subscription_id="sub_TEST0002").update(
            {Subscription.starts_at: utcnow() - timedelta(minutes=1)})
    billing_env.set("sub_TEST0001", status="cancelled")
    billing_env.set("sub_TEST0002", status="active")
    billing.sync_org(org_user.org_id)
    s = billing.summary(org_user.org_id)
    assert s.plan_key == "team" and s.subscription.provider_subscription_id == "sub_TEST0002"
    assert s.switch is None


def test_switch_reuses_unfinished_and_discard(org_user, billing_env):
    _active_pro(org_user, billing_env)
    a = billing.switch_plan(org_user.org_id, org_user.user_id, "team")
    assert billing.switch_plan(org_user.org_id, org_user.user_id, "team") == a
    assert len(billing_env.created) == 2  # checkout + one switch
    billing.discard_switch(org_user.org_id)
    assert billing.summary(org_user.org_id).switch is None
    billing.sync_org(org_user.org_id)  # discarded rows are not re-synced back to life
    assert billing.summary(org_user.org_id).switch is None


def test_confirmed_switch_cannot_be_discarded_or_cancelled(org_user, billing_env):
    _active_pro(org_user, billing_env)
    billing.switch_plan(org_user.org_id, org_user.user_id, "team")
    billing_env.set("sub_TEST0002", status="authenticated")
    with session_scope() as s:  # authorised, but before the old one was cancelled
        s.query(Subscription).filter_by(provider_subscription_id="sub_TEST0002").update(
            {Subscription.status: "authenticated"})
    with pytest.raises(billing.BillingError, match="can't be undone"):
        billing.discard_switch(org_user.org_id)
    with pytest.raises(billing.BillingError, match="already confirmed"):
        billing.cancel(org_user.org_id)


def test_cancel_discards_unconfirmed_switch(org_user, billing_env):
    _active_pro(org_user, billing_env)
    billing.switch_plan(org_user.org_id, org_user.user_id, "team")
    billing.cancel(org_user.org_id)
    assert billing.summary(org_user.org_id).switch is None


@pytest.mark.parametrize("setup,target,msg", [
    ("none", "team", "need an active subscription"),
    ("active", "pro", "already on Pro"),
    ("cancelled", "team", "already set to end"),
    ("active", "free", "isn't available"),
])
def test_switch_rejections(org_user, billing_env, setup, target, msg):
    if setup != "none":
        _active_pro(org_user, billing_env)
    if setup == "cancelled":
        billing.cancel(org_user.org_id)
    with pytest.raises(billing.BillingError, match=msg):
        billing.switch_plan(org_user.org_id, org_user.user_id, target)


def test_switch_refused_when_period_ends_soon(org_user, billing_env):
    soon = int((utcnow() + timedelta(minutes=20)).timestamp())
    _active_pro(org_user, billing_env, current_end=soon)
    with pytest.raises(billing.BillingError, match="ends too soon"):
        billing.switch_plan(org_user.org_id, org_user.user_id, "team")


def test_webhook_finalises_switch(org_user, billing_env):
    from tests.test_billing import _event, _signed

    _active_pro(org_user, billing_env)
    billing.switch_plan(org_user.org_id, org_user.user_id, "team")
    billing_env.set("sub_TEST0002", status="authenticated")
    body, sig = _signed(_event("sub_TEST0002", "subscription.authenticated", "authenticated"))
    assert billing.handle_webhook(body, sig, "evt_auth") == "processed"
    assert billing_env.cancelled == [("sub_TEST0001", True)]
