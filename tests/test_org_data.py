"""Organisation defaults, onboarding, export and deletion."""
import json

import pytest

from config.constants import DEFAULT_COST_ASSUMPTIONS
from db import session_scope
from db.models import Organization, Scenario, User
from economics.engine import RouteInputs, compute_route_economics
from services import account_data, accounts, billing, invitations, onboarding, org_settings, scenarios, sessions
from services.accounts import AccountError
from tests.test_billing import billing_env  # noqa: F401
from tests.test_billing_sprint4 import _active_pro


@pytest.fixture(autouse=True)
def _unlimited_seats(request):
    """These tests are about invites/permissions, not seat counts (see test_sprint5.py)."""
    if "org_user" in request.fixturenames:
        from db.models import Organization
        org_user = request.getfixturevalue("org_user")
        with session_scope() as s:
            s.get(Organization, org_user.org_id).plan = "team"


# ── Cost defaults ─────────────────────────────────────────────────────────────

def test_cost_defaults_default_to_benchmarks(org_user):
    assert org_settings.cost_defaults(org_user.org_id) == DEFAULT_COST_ASSUMPTIONS
    assert org_settings.custom_cost_defaults(org_user.org_id) == {}


def test_save_stores_only_overrides_and_persists(org_user):
    vals = dict(DEFAULT_COST_ASSUMPTIONS, atf_price_inr_per_litre=99.5, overhead_pct_of_revenue=0.0)
    saved = org_settings.save_cost_defaults(org_user.org_id, "owner", vals)
    assert saved == {"atf_price_inr_per_litre": 99.5, "overhead_pct_of_revenue": 0.0}
    d = org_settings.cost_defaults(org_user.org_id)
    assert d["atf_price_inr_per_litre"] == 99.5 and d["crew_cost_pct_of_revenue"] == 0.12
    # The engine honours them, including the explicit zero.
    e = compute_route_economics(RouteInputs("DEL", "BOM", "6E", "A320neo", 1, 0.8), defaults=d)
    assert e.overhead_cost_inr == 0


@pytest.mark.parametrize("key,value", [("atf_price_inr_per_litre", 5000), ("crew_cost_pct_of_revenue", 2),
                                       ("usd_inr_rate", "abc")])
def test_save_validates(org_user, key, value):
    with pytest.raises(AccountError):
        org_settings.save_cost_defaults(org_user.org_id, "owner", {key: value})


def test_members_cannot_change_defaults_and_reset_works(org_user):
    with pytest.raises(AccountError, match="owners and admins"):
        org_settings.save_cost_defaults(org_user.org_id, "member", {"usd_inr_rate": 90})
    org_settings.save_cost_defaults(org_user.org_id, "admin", {"usd_inr_rate": 90})
    org_settings.reset_cost_defaults(org_user.org_id, "owner")
    assert org_settings.custom_cost_defaults(org_user.org_id) == {}


def test_defaults_are_per_organisation(org_user):
    other = accounts.register("o@example.com", "O", "long-enough-pw", "Other")
    org_settings.save_cost_defaults(org_user.org_id, "owner", {"usd_inr_rate": 90})
    assert org_settings.custom_cost_defaults(other.org_id) == {}


# ── Onboarding ────────────────────────────────────────────────────────────────

def test_onboarding_progress_and_dismiss(org_user):
    done = lambda: {s.key: s.done for s in onboarding.steps(org_user.org_id, sample_viewed=False)}
    assert not any(done().values())
    scenarios.save(org_user.org_id, org_user.user_id, "First", {}, {})
    org_settings.save_cost_defaults(org_user.org_id, "owner", {"usd_inr_rate": 90})
    invitations.create(org_user.org_id, org_user.user_id, "owner")
    assert all(done().values())  # sample counts as done once a scenario exists
    assert onboarding.should_show(org_user.org_id)
    onboarding.dismiss(org_user.org_id)
    assert not onboarding.should_show(org_user.org_id)


# ── Export ────────────────────────────────────────────────────────────────────

def test_export_contents_exclude_secrets(org_user):
    scenarios.save(org_user.org_id, org_user.user_id, "Base", {"lf": 0.8}, {"margin_pct": 3.1})
    sessions.create(org_user.user_id, org_user.org_id)
    invitations.create(org_user.org_id, org_user.user_id, "owner", email="x@example.com")
    raw = account_data.export_json(org_user.org_id, "owner")
    data = json.loads(raw)
    assert data["organisation"]["name"] == "Pune Route Dev"
    assert data["members"][0]["email"] == "owner@example.com"
    assert data["scenarios"][0]["economics"]["margin_pct"] == 3.1
    assert data["pending_invites"][0]["email"] == "x@example.com"
    text = raw.decode()
    for secret_field in ("password", "token", "$2b$"):
        assert secret_field not in text


def test_export_requires_admin(org_user):
    with pytest.raises(AccountError):
        account_data.export_org(org_user.org_id, "member")


# ── Deletion ──────────────────────────────────────────────────────────────────

def test_delete_requires_owner_and_exact_name(org_user):
    with pytest.raises(AccountError, match="Only the owner"):
        account_data.delete_org(org_user.org_id, "admin", "Pune Route Dev")
    with pytest.raises(AccountError, match="exactly"):
        account_data.delete_org(org_user.org_id, "owner", "pune route dev")


def test_delete_removes_org_data_and_orphaned_users(org_user):
    member = invitations.accept(invitations.create(org_user.org_id, org_user.user_id, "owner"),
                                "m@example.com", "M", "long-enough-pw")
    other = accounts.register("o@example.com", "O", "long-enough-pw", "Other")
    scenarios.save(org_user.org_id, org_user.user_id, "Base", {}, {})
    scenarios.save(other.org_id, other.user_id, "Keep me", {}, {})
    token = sessions.create(org_user.user_id, org_user.org_id)

    account_data.delete_org(org_user.org_id, "owner", "Pune Route Dev")

    with session_scope() as s:
        assert s.get(Organization, org_user.org_id) is None
        assert s.get(User, org_user.user_id) is None and s.get(User, member.user_id) is None
        assert s.query(Scenario).filter_by(org_id=org_user.org_id).count() == 0
    assert sessions.resolve(token) is None
    assert scenarios.list_names(other.org_id) == ["Keep me"]  # other orgs untouched


def test_delete_cancels_live_subscription_first(org_user, billing_env):
    _active_pro(org_user, billing_env)
    account_data.delete_org(org_user.org_id, "owner", "Pune Route Dev")
    assert billing_env.cancelled == [("sub_TEST0001", False)]


def test_delete_aborts_if_cancel_fails(org_user, billing_env):
    _active_pro(org_user, billing_env)
    billing_env.fail_cancel = True
    with pytest.raises(AccountError, match="nothing was deleted"):
        account_data.delete_org(org_user.org_id, "owner", "Pune Route Dev")
    with session_scope() as s:
        assert s.get(Organization, org_user.org_id) is not None
