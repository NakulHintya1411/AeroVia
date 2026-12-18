"""Billing: free trial, Razorpay subscriptions, and the plan an organisation is on.

How an organisation's plan is decided (effective_plan_key): the best of
  * its base plan (organizations.plan, normally "free"; an admin can set a comp plan),
  * "pro" while its free trial is running,
  * the plan of any subscription whose status still grants access.

Razorpay is the source of truth for subscription state. Webhooks and the
Billing page don't trust payload contents for state; they re-fetch the
subscription from the API and store what it says, so out-of-order or replayed
webhooks can't move a subscription backwards.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config.plans import PLANS, get_plan
from config.settings import get_settings
from db import session_scope
from db.models import Organization, Subscription, WebhookEvent, utcnow

log = logging.getLogger(__name__)

TRIAL_PLAN = "pro"
PAID_PLANS = ("pro", "team")
PLAN_RANK = {"free": 0, "pro": 1, "team": 2}

# Statuses in which the customer keeps the paid plan. "pending" means a renewal
# charge failed and Razorpay is retrying; access continues during retries.
ACCESS_STATUSES = {"authenticated", "active", "pending"}
# Statuses that can still change at Razorpay, so they're worth re-syncing.
LIVE_STATUSES = {"created", "authenticated", "active", "pending", "halted", "paused"}

# Billing cycles to authorise. Razorpay requires a finite count; 120 monthly cycles = 10 years.
DEFAULT_TOTAL_COUNT = 120


class BillingError(Exception):
    """Raised with a message that is safe to show to the user."""


class BillingNotConfigured(BillingError):
    pass


class InvalidWebhookSignature(Exception):
    pass


class WebhookNotConfigured(Exception):
    pass


# ── Payment provider gateway ──────────────────────────────────────────────────

class Gateway(Protocol):
    def create_subscription(self, data: dict) -> dict: ...
    def fetch_subscription(self, subscription_id: str) -> dict: ...
    def cancel_subscription(self, subscription_id: str, at_cycle_end: bool) -> dict: ...
    def fetch_plan(self, plan_id: str) -> dict: ...
    def list_invoices(self, subscription_id: str) -> list[dict]: ...


class RazorpayGateway:
    """Thin wrapper over the official SDK so tests can swap in a fake."""

    def __init__(self, key_id: str, key_secret: str):
        import razorpay

        self._client = razorpay.Client(auth=(key_id, key_secret))
        self._client.set_app_details({"title": "AeroVia", "version": "sprint-2"})

    def create_subscription(self, data: dict) -> dict:
        return self._call(self._client.subscription.create, data)

    def fetch_subscription(self, subscription_id: str) -> dict:
        return self._call(self._client.subscription.fetch, subscription_id)

    def cancel_subscription(self, subscription_id: str, at_cycle_end: bool) -> dict:
        return self._call(self._client.subscription.cancel, subscription_id,
                          {"cancel_at_cycle_end": bool(at_cycle_end)})

    def fetch_plan(self, plan_id: str) -> dict:
        return self._call(self._client.plan.fetch, plan_id)

    def list_invoices(self, subscription_id: str) -> list[dict]:
        result = self._call(self._client.invoice.all, {"subscription_id": subscription_id})
        return list(result.get("items") or [])

    @staticmethod
    def _call(fn, *args):
        import razorpay.errors as rzp_errors
        import requests

        try:
            return fn(*args)
        except rzp_errors.BadRequestError as e:
            log.warning("Razorpay rejected a request: %s", e)
            raise BillingError(f"The payment provider rejected the request: {e}") from e
        except (rzp_errors.ServerError, rzp_errors.GatewayError) as e:
            log.warning("Razorpay server error: %s", e)
            raise BillingError("The payment provider had a problem. Please try again shortly.") from e
        except requests.RequestException as e:
            log.warning("Couldn't reach Razorpay: %s", e)
            raise BillingError("Couldn't reach the payment provider. Please try again.") from e


def default_gateway() -> Gateway:
    s = get_settings()
    if not (s.razorpay_key_id and s.razorpay_key_secret):
        raise BillingNotConfigured("Billing isn't set up on this server yet.")
    return RazorpayGateway(s.razorpay_key_id, s.razorpay_key_secret)


# ── Plan resolution ───────────────────────────────────────────────────────────

def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _from_unix(ts: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc) if ts else None
    except (TypeError, ValueError, OSError):
        return None


def trial_end_for_new_org(now: Optional[datetime] = None) -> Optional[datetime]:
    days = get_settings().trial_days
    return (now or utcnow()) + timedelta(days=days) if days > 0 else None


def trial_active(org: Organization, now: Optional[datetime] = None) -> bool:
    ends = _as_utc(org.trial_ends_at)
    return bool(ends and ends > (now or utcnow()))


def _started(sub: Subscription, now: Optional[datetime] = None) -> bool:
    """A plan-switch subscription grants nothing until its start date."""
    starts = _as_utc(sub.starts_at)
    return starts is None or starts <= (now or utcnow())


def _grants_access(sub: Subscription, now: Optional[datetime] = None) -> bool:
    return sub.status in ACCESS_STATUSES and _started(sub, now)


def effective_plan_key(session: Session, org: Organization, now: Optional[datetime] = None) -> str:
    keys = [org.plan if org.plan in PLANS else "free"]
    if trial_active(org, now):
        keys.append(TRIAL_PLAN)
    subs = session.scalars(
        select(Subscription).where(Subscription.org_id == org.id, Subscription.status.in_(ACCESS_STATUSES))
    )
    keys += [x.plan_key for x in subs if _started(x, now)]
    return max(keys, key=lambda k: PLAN_RANK.get(k, 0))


def effective_plan_for_org_id(org_id: int) -> str:
    with session_scope() as s:
        org = s.get(Organization, org_id)
        return effective_plan_key(s, org) if org else "free"


def plan_key_for_plan_id(plan_id: Optional[str]) -> Optional[str]:
    for key, pid in get_settings().razorpay_plan_ids.items():
        if pid and pid == plan_id:
            return key
    return None


# ── Summary for the Billing page ──────────────────────────────────────────────

@dataclass(frozen=True)
class SubscriptionInfo:
    provider_subscription_id: str
    plan_key: str
    status: str
    current_period_end: Optional[datetime]
    cancel_at_period_end: bool
    checkout_url: Optional[str]


@dataclass(frozen=True)
class SwitchInfo:
    """A pending plan switch: a new subscription that starts when the current one ends."""
    plan_key: str
    status: str  # created (customer hasn't authorised yet) | authenticated (confirmed)
    starts_at: Optional[datetime]
    checkout_url: Optional[str]


@dataclass(frozen=True)
class BillingSummary:
    plan_key: str
    base_plan: str
    trial_ends_at: Optional[datetime]
    trial_active: bool
    subscription: Optional[SubscriptionInfo]  # the one granting access, else the latest live one
    billing_configured: bool
    switch: Optional[SwitchInfo] = None

    @property
    def trial_days_left(self) -> int:
        if not (self.trial_active and self.trial_ends_at):
            return 0
        return max(0, (self.trial_ends_at - utcnow()).days + 1)


def summary(org_id: int) -> BillingSummary:
    with session_scope() as s:
        org = s.get(Organization, org_id)
        if org is None:
            raise BillingError("Organisation not found.")
        subs = list(s.scalars(
            select(Subscription).where(Subscription.org_id == org_id).order_by(Subscription.id.desc())
        ))
        current = next((x for x in subs if _grants_access(x)), None) \
            or next((x for x in subs if x.status in LIVE_STATUSES and x.replaces_subscription_id is None), None)
        info = None
        if current is not None:
            info = SubscriptionInfo(current.provider_subscription_id, current.plan_key, current.status,
                                    _as_utc(current.current_period_end), current.cancel_at_period_end,
                                    current.checkout_url)
        switch = None
        if current is not None:
            pending = next((x for x in subs if x.replaces_subscription_id == current.provider_subscription_id
                            and x.status in ("created", "authenticated") and not _started(x)), None)
            if pending is not None:
                switch = SwitchInfo(pending.plan_key, pending.status, _as_utc(pending.starts_at),
                                    pending.checkout_url)
        return BillingSummary(
            plan_key=effective_plan_key(s, org),
            base_plan=org.plan,
            trial_ends_at=_as_utc(org.trial_ends_at),
            trial_active=trial_active(org),
            subscription=info,
            billing_configured=get_settings().billing_configured,
            switch=switch,
        )


def plan_price(plan_key: str, gateway: Optional[Gateway] = None) -> Optional[dict]:
    """Price of a paid plan as configured in Razorpay: {amount, currency, period, interval}."""
    plan_id = get_settings().razorpay_plan_ids.get(plan_key)
    if not plan_id:
        return None
    plan = (gateway or default_gateway()).fetch_plan(plan_id)
    item = plan.get("item") or {}
    return {
        "amount": (item.get("amount") or 0) / 100,  # Razorpay amounts are in paise
        "currency": item.get("currency", "INR"),
        "period": plan.get("period"),
        "interval": plan.get("interval", 1),
    }


# ── Applying provider state ───────────────────────────────────────────────────

def _apply_entity(session: Session, entity: dict) -> Optional[Subscription]:
    """Store a Razorpay subscription object. Creates the row if we haven't seen it."""
    sub_id = entity.get("id")
    if not sub_id:
        return None
    sub = session.scalar(select(Subscription).where(Subscription.provider_subscription_id == sub_id))
    plan_id = entity.get("plan_id") or ""
    notes = entity.get("notes") or {}
    if isinstance(notes, list):  # Razorpay sends [] when there are no notes
        notes = {}

    if sub is None:
        # Several environments (local, staging, production) can share one Razorpay
        # account and all number organisations from 1. Only adopt a subscription
        # this environment created, so e.g. a local test can't land on staging's org 1.
        env = get_settings().environment
        if notes.get("env") != env:
            log.warning("Ignoring Razorpay subscription %s from environment %r (this is %r)",
                        sub_id, notes.get("env"), env)
            return None
        try:
            org_id = int(notes.get("org_id"))
        except (TypeError, ValueError):
            log.warning("Ignoring Razorpay subscription %s with no org_id note", sub_id)
            return None
        if session.get(Organization, org_id) is None:
            log.warning("Ignoring Razorpay subscription %s for unknown org %s", sub_id, org_id)
            return None
        plan_key = plan_key_for_plan_id(plan_id) or notes.get("plan_key")
        if plan_key not in PAID_PLANS:
            log.warning("Ignoring Razorpay subscription %s with unknown plan %s", sub_id, plan_id)
            return None
        sub = Subscription(org_id=org_id, provider_subscription_id=sub_id,
                           provider_plan_id=plan_id, plan_key=plan_key)
        session.add(sub)
    elif plan_id and plan_id != sub.provider_plan_id:
        sub.provider_plan_id = plan_id
        sub.plan_key = plan_key_for_plan_id(plan_id) or sub.plan_key


    status = entity.get("status") or sub.status or "created"
    sub.status = status
    sub.current_period_end = _from_unix(entity.get("current_end")) or sub.current_period_end
    if entity.get("short_url"):
        sub.checkout_url = entity["short_url"]
    if status in ("cancelled", "completed", "expired"):
        sub.cancel_at_period_end = False
    session.flush()
    return sub


def sync_subscription(provider_subscription_id: str, gateway: Optional[Gateway] = None) -> Optional[str]:
    """Re-fetch one subscription from Razorpay and store it. Returns its status."""
    entity = (gateway or default_gateway()).fetch_subscription(provider_subscription_id)
    with session_scope() as s:
        sub = _apply_entity(s, entity)
        return sub.status if sub else None


def sync_org(org_id: int, gateway: Optional[Gateway] = None) -> None:
    """Refresh every subscription of the org that can still change."""
    with session_scope() as s:
        ids = list(s.scalars(
            select(Subscription.provider_subscription_id).where(
                Subscription.org_id == org_id, Subscription.status.in_(LIVE_STATUSES)
            )
        ))
    if not ids:
        return
    gw = gateway or default_gateway()
    for sid in ids:
        sync_subscription(sid, gw)
    finalise_switches(org_id, gw)


# ── Customer actions ──────────────────────────────────────────────────────────

def start_checkout(org_id: int, user_id: Optional[int], plan_key: str,
                   gateway: Optional[Gateway] = None) -> str:
    """Return a Razorpay payment link for subscribing the org to `plan_key`."""
    settings = get_settings()
    if not settings.billing_configured:
        raise BillingNotConfigured("Billing isn't set up on this server yet.")
    plan_id = settings.razorpay_plan_ids.get(plan_key)
    if plan_key not in PAID_PLANS or not plan_id:
        raise BillingError("That plan isn't available.")
    gw = gateway or default_gateway()

    with session_scope() as s:
        existing = list(s.scalars(
            select(Subscription).where(Subscription.org_id == org_id, Subscription.status.in_(LIVE_STATUSES))
        ))
    for sub in existing:
        if sub.status in ACCESS_STATUSES:
            raise BillingError(
                f"Your organisation already has an active {get_plan(sub.plan_key).label} subscription. "
                "To change plans, cancel at the end of the period, then subscribe to the new plan."
            )

    # Reuse an unpaid checkout for the same plan instead of creating duplicates
    # (never a plan-switch subscription, which starts in the future).
    for sub in existing:
        if sub.status == "created" and sub.provider_plan_id == plan_id and sub.replaces_subscription_id is None:
            status = sync_subscription(sub.provider_subscription_id, gw)
            if status == "created" and sub.checkout_url:
                return sub.checkout_url
            if status in ACCESS_STATUSES:
                raise BillingError("This subscription is already paid. Refresh the page to see it.")

    entity = gw.create_subscription({
        "plan_id": plan_id,
        "total_count": DEFAULT_TOTAL_COUNT,
        "quantity": 1,
        "customer_notify": True,
        "notes": {"org_id": str(org_id), "plan_key": plan_key, "env": settings.environment},
    })
    with session_scope() as s:
        sub = _apply_entity(s, entity)
        if sub is None:
            raise BillingError("The payment provider returned an unexpected response.")
        sub.created_by = user_id
        url = sub.checkout_url
    if not url:
        raise BillingError("The payment provider didn't return a payment link.")
    return url


def _current_subscription(s, org_id: int) -> Optional[Subscription]:
    """The subscription the org is on right now (not a future plan switch)."""
    subs = s.scalars(select(Subscription).where(
        Subscription.org_id == org_id, Subscription.status.in_(ACCESS_STATUSES)
    ).order_by(Subscription.id.desc()))
    return next((x for x in subs if _started(x)), None)


def _cancel_at_cycle_end(sid: str, gw: Gateway) -> Optional[datetime]:
    entity = gw.cancel_subscription(sid, at_cycle_end=True)
    with session_scope() as s:
        sub = _apply_entity(s, entity) if entity.get("id") == sid else None
        if sub is None:
            sub = s.scalar(select(Subscription).where(Subscription.provider_subscription_id == sid))
        sub.cancel_at_period_end = sub.status not in ("cancelled", "completed", "expired")
        return _as_utc(sub.current_period_end)


def cancel(org_id: int, gateway: Optional[Gateway] = None) -> datetime | None:
    """Cancel the org's paid subscription at the end of the current billing period.

    An unconfirmed plan switch for it is discarded too.
    """
    with session_scope() as s:
        sub = _current_subscription(s, org_id)
        if sub is None:
            raise BillingError("There's no active subscription to cancel.")
        sid = sub.provider_subscription_id
        if any(x.status == "authenticated" for x in _switches_for(s, sid)):
            raise BillingError("A plan switch is already confirmed, so this plan already ends at the end "
                               "of the period.")
    ends = _cancel_at_cycle_end(sid, gateway or default_gateway())
    with session_scope() as s:
        for x in _switches_for(s, sid):
            if x.status == "created":
                x.status = "discarded"
    return ends


# ── Plan switch at period end ─────────────────────────────────────────────────
# Razorpay can't change the plan of a subscription paid by Indian card, UPI or
# e-mandate. Instead the customer authorises a NEW subscription that starts when
# the current period ends (Razorpay takes a refundable ₹5 authorisation). Once it
# is authorised, the old subscription is cancelled at the end of its cycle, so
# one ends exactly when the other starts. The new one grants nothing until then.

def _switches_for(s, sid: str) -> list[Subscription]:
    return list(s.scalars(select(Subscription).where(Subscription.replaces_subscription_id == sid)))


def switch_plan(org_id: int, user_id: Optional[int], new_plan_key: str,
                gateway: Optional[Gateway] = None) -> str:
    """Create the subscription for the new plan; returns the link where the customer authorises it."""
    settings = get_settings()
    plan_id = settings.razorpay_plan_ids.get(new_plan_key)
    if new_plan_key not in PAID_PLANS or not plan_id:
        raise BillingError("That plan isn't available.")
    with session_scope() as s:
        cur = _current_subscription(s, org_id)
        if cur is None or cur.status != "active":
            raise BillingError("Plan changes need an active subscription.")
        if cur.plan_key == new_plan_key:
            raise BillingError(f"You're already on {get_plan(new_plan_key).label}.")
        if cur.cancel_at_period_end:
            raise BillingError("This subscription is already set to end. Subscribe to the new plan once it ends.")
        ends = _as_utc(cur.current_period_end)
        if ends is None or ends - utcnow() < timedelta(hours=1):
            raise BillingError("Your billing period ends too soon to schedule a switch. Try again after renewal.")
        for x in _switches_for(s, cur.provider_subscription_id):
            if x.status == "authenticated":
                raise BillingError(f"A switch to {get_plan(x.plan_key).label} is already confirmed.")
            if x.status == "created" and x.plan_key == new_plan_key and x.checkout_url:
                return x.checkout_url  # reuse the unfinished one
            if x.status == "created":
                x.status = "discarded"  # switching to a different plan instead
        cur_sid = cur.provider_subscription_id

    entity = (gateway or default_gateway()).create_subscription({
        "plan_id": plan_id,
        "total_count": DEFAULT_TOTAL_COUNT,
        "quantity": 1,
        "customer_notify": True,
        "start_at": int(ends.timestamp()),
        "notes": {"org_id": str(org_id), "plan_key": new_plan_key, "env": settings.environment,
                  "replaces": cur_sid},
    })
    with session_scope() as s:
        sub = _apply_entity(s, entity)
        if sub is None:
            raise BillingError("The payment provider returned an unexpected response.")
        sub.starts_at = ends
        sub.replaces_subscription_id = cur_sid
        sub.created_by = user_id
        url = sub.checkout_url
    if not url:
        raise BillingError("The payment provider didn't return an authorisation link.")
    return url


def discard_switch(org_id: int) -> None:
    """Forget a switch the customer hasn't authorised (Razorpay expires it at its start date)."""
    with session_scope() as s:
        cur = _current_subscription(s, org_id)
        pending = _switches_for(s, cur.provider_subscription_id) if cur else []
        if any(x.status == "authenticated" for x in pending):
            raise BillingError("This switch is already confirmed and can't be undone.")
        for x in pending:
            if x.status == "created":
                x.status = "discarded"


def finalise_switches(org_id: int, gateway: Optional[Gateway] = None) -> int:
    """Once a switch is authorised, end the old subscription at its cycle end. Returns how many."""
    with session_scope() as s:
        todo = []
        for new in s.scalars(select(Subscription).where(
                Subscription.org_id == org_id, Subscription.replaces_subscription_id.is_not(None),
                Subscription.status.in_(("authenticated", "active")))):
            old = s.scalar(select(Subscription).where(
                Subscription.provider_subscription_id == new.replaces_subscription_id))
            if old is not None and old.status in ("active", "authenticated") and not old.cancel_at_period_end:
                todo.append(old.provider_subscription_id)
    if todo:
        gw = gateway or default_gateway()
        for sid in todo:
            _cancel_at_cycle_end(sid, gw)
    return len(todo)


def invoices(org_id: int, gateway: Optional[Gateway] = None, limit_subscriptions: int = 5) -> list[dict]:
    """Razorpay invoices for the organisation's recent subscriptions, newest first."""
    with session_scope() as s:
        sids = list(s.scalars(
            select(Subscription.provider_subscription_id).where(
                Subscription.org_id == org_id, Subscription.status != "created"
            ).order_by(Subscription.id.desc()).limit(limit_subscriptions)
        ))
    if not sids:
        return []
    gw = gateway or default_gateway()
    out = []
    for sid in sids:
        for inv in gw.list_invoices(sid):
            out.append({
                "id": inv.get("id"),
                "date": _from_unix(inv.get("paid_at") or inv.get("issued_at") or inv.get("created_at")),
                "period_start": _from_unix(inv.get("billing_start")),
                "period_end": _from_unix(inv.get("billing_end")),
                "amount": (inv.get("amount") or 0) / 100,
                "amount_paid": (inv.get("amount_paid") or 0) / 100,
                "currency": inv.get("currency", "INR"),
                "status": inv.get("status"),
                "url": inv.get("short_url"),
            })
    return sorted(out, key=lambda i: i["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)


def cancel_all_now(org_id: int, gateway: Optional[Gateway] = None) -> int:
    """Cancel every subscription that could still charge the org, immediately.

    Used before deleting an organisation. Raises BillingError if any cancel fails,
    so the caller can stop before deleting data while a subscription is still live.
    """
    with session_scope() as s:
        sids = list(s.scalars(select(Subscription.provider_subscription_id).where(
            Subscription.org_id == org_id,
            Subscription.status.in_(ACCESS_STATUSES | {"halted", "paused"}),
        )))
    if not sids:
        return 0
    gw = gateway or default_gateway()
    for sid in sids:
        entity = gw.cancel_subscription(sid, at_cycle_end=False)
        with session_scope() as s:
            _apply_entity(s, entity)
    return len(sids)


# ── Webhooks ──────────────────────────────────────────────────────────────────

def verify_signature(raw_body: bytes, signature: Optional[str], secret: str) -> bool:
    if not signature or not secret:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def handle_webhook(raw_body: bytes, signature: Optional[str], event_id: Optional[str],
                   gateway: Optional[Gateway] = None) -> str:
    """Process one Razorpay webhook delivery. Returns 'processed', 'duplicate' or 'ignored'.

    Raises InvalidWebhookSignature for forged/garbled requests and lets other
    errors propagate so the endpoint answers 5xx and Razorpay retries.
    """
    secret = get_settings().razorpay_webhook_secret
    if not secret:
        raise WebhookNotConfigured("RAZORPAY_WEBHOOK_SECRET is not set.")
    if not verify_signature(raw_body, signature, secret):
        raise InvalidWebhookSignature()

    event = json.loads(raw_body)
    event_type = str(event.get("event", ""))
    if not event_type.startswith("subscription."):
        return "ignored"
    entity = (((event.get("payload") or {}).get("subscription") or {}).get("entity")) or {}
    sub_id = entity.get("id")
    if not sub_id:
        return "ignored"

    # Razorpay can deliver an event more than once; fall back to a payload hash if
    # the event-id header is missing.
    dedupe_id = (event_id or "").strip() or "sha256:" + hashlib.sha256(raw_body).hexdigest()
    with session_scope() as s:
        if s.scalar(select(WebhookEvent.id).where(WebhookEvent.provider == "razorpay",
                                                  WebhookEvent.event_id == dedupe_id)):
            return "duplicate"

    # Source of truth is the API, not the payload (events can arrive out of order).
    # If the fetch fails, the exception propagates and Razorpay retries later.
    gw = gateway or default_gateway()
    current = gw.fetch_subscription(sub_id)

    try:
        with session_scope() as s:
            s.add(WebhookEvent(provider="razorpay", event_id=dedupe_id[:100], event_type=event_type[:60]))
            s.flush()
            sub = _apply_entity(s, current)
            org_id = sub.org_id if sub is not None else None
    except IntegrityError:
        # A concurrent delivery of the same event got there first.
        return "duplicate"

    # If this event confirmed a plan switch, end the old subscription at its cycle end.
    # Best effort: the event is already recorded, and the Billing page retries this on load.
    if org_id is not None:
        try:
            finalise_switches(org_id, gw)
        except BillingError:
            log.exception("Couldn't finalise a plan switch for org %s; will retry on next sync", org_id)
    return "processed"
