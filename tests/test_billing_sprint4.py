"""Environment tagging, invoices and cancel-all."""
import pytest

from config.settings import get_settings
from services import billing
from tests.test_billing import PLAN_PRO, PLAN_TEAM, _event, _signed, billing_env  # noqa: F401


def _active_pro(org_user, gw, current_end=1893456000):
    billing.start_checkout(org_user.org_id, org_user.user_id, "pro")
    gw.set("sub_TEST0001", status="active", current_end=current_end)
    billing.sync_org(org_user.org_id)


# ── Environment tag ───────────────────────────────────────────────────────────

def test_checkout_tags_subscription_with_environment(org_user, billing_env, monkeypatch):
    monkeypatch.setenv("AEROVIA_ENV", "staging")
    get_settings.cache_clear()
    billing.start_checkout(org_user.org_id, org_user.user_id, "pro")
    assert billing_env.created[0]["notes"]["env"] == "staging"


@pytest.mark.parametrize("notes_env", ["production", None])
def test_webhook_ignores_subscriptions_from_other_or_unknown_environment(org_user, billing_env, notes_env):
    notes = {"org_id": str(org_user.org_id), "plan_key": "team"}
    if notes_env:
        notes["env"] = notes_env
    billing_env.subs["sub_FOREIGN"] = {"id": "sub_FOREIGN", "plan_id": PLAN_TEAM, "status": "active",
                                       "notes": notes}
    body, sig = _signed(_event("sub_FOREIGN"))
    billing.handle_webhook(body, sig, "evt_foreign")
    assert billing.effective_plan_for_org_id(org_user.org_id) == "free"


def test_known_subscription_still_updates_without_tag(org_user, billing_env):
    """Rows created before tagging existed keep syncing (matched by id, not notes)."""
    _active_pro(org_user, billing_env)
    billing_env.subs["sub_TEST0001"]["notes"] = {"org_id": str(org_user.org_id)}  # legacy, no env
    billing_env.set("sub_TEST0001", status="halted")
    billing.sync_org(org_user.org_id)
    assert billing.summary(org_user.org_id).subscription.status == "halted"


# ── Invoices and cancel-all ───────────────────────────────────────────────────

def test_invoices_mapped_and_sorted(org_user, billing_env):
    _active_pro(org_user, billing_env)
    billing_env.invoices_by_sub["sub_TEST0001"] = [
        {"id": "inv_1", "status": "paid", "amount": 200000, "amount_paid": 200000, "currency": "INR",
         "paid_at": 1765000000, "billing_start": 1765000000, "billing_end": 1767600000,
         "short_url": "https://rzp.io/i/inv1"},
        {"id": "inv_2", "status": "issued", "amount": 200000, "currency": "INR",
         "issued_at": 1767600000, "short_url": "https://rzp.io/i/inv2"},
    ]
    invs = billing.invoices(org_user.org_id)
    assert [i["id"] for i in invs] == ["inv_2", "inv_1"]
    assert invs[1]["amount"] == 2000.0 and invs[1]["status"] == "paid"
    assert invs[1]["url"] == "https://rzp.io/i/inv1"


def test_invoices_empty_without_paid_subscription(org_user, billing_env):
    billing.start_checkout(org_user.org_id, org_user.user_id, "pro")  # unpaid "created"
    assert billing.invoices(org_user.org_id) == []


def test_cancel_all_now_cancels_immediately(org_user, billing_env):
    _active_pro(org_user, billing_env)
    assert billing.cancel_all_now(org_user.org_id) == 1
    assert billing_env.cancelled == [("sub_TEST0001", False)]
    assert billing.effective_plan_for_org_id(org_user.org_id) == "free"
