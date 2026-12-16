"""Data export and organisation deletion (owner self-service, DPDP-style rights)."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import delete, func, select

from db import session_scope
from db.models import (Invitation, Membership, Organization, Scenario, Subscription, UsageEvent,
                       User, utcnow)
from services.accounts import AccountError

EXPORT_FORMAT_VERSION = 1


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def export_org(org_id: int, actor_role: str) -> dict[str, Any]:
    """Everything the organisation has stored in AeroVia, as plain JSON-able data.

    Password hashes, session tokens and invite tokens are never included.
    """
    if actor_role not in ("owner", "admin"):
        raise AccountError("Only owners and admins can export organisation data.")
    with session_scope() as s:
        org = s.get(Organization, org_id)
        if org is None:
            raise AccountError("Organisation not found.")
        members = s.execute(
            select(User.name, User.email, Membership.role, Membership.created_at)
            .join(Membership, Membership.user_id == User.id).where(Membership.org_id == org_id)
            .order_by(Membership.id)
        ).all()
        scenarios = s.scalars(select(Scenario).where(Scenario.org_id == org_id).order_by(Scenario.id)).all()
        subs = s.scalars(select(Subscription).where(Subscription.org_id == org_id).order_by(Subscription.id)).all()
        usage = s.execute(
            select(UsageEvent.kind, func.count(UsageEvent.id), func.sum(UsageEvent.input_tokens),
                   func.sum(UsageEvent.output_tokens))
            .where(UsageEvent.org_id == org_id).group_by(UsageEvent.kind)
        ).all()
        invites = s.scalars(select(Invitation).where(
            Invitation.org_id == org_id, Invitation.accepted_at.is_(None), Invitation.revoked_at.is_(None)
        )).all()
        return {
            "format_version": EXPORT_FORMAT_VERSION,
            "exported_at": _iso(utcnow()),
            "organisation": {"name": org.name, "base_plan": org.plan, "created_at": _iso(org.created_at),
                             "trial_ends_at": _iso(org.trial_ends_at), "settings": org.settings or {}},
            "members": [{"name": n, "email": e, "role": r, "joined_at": _iso(j)} for n, e, r, j in members],
            "scenarios": [{"name": x.name, "inputs": x.inputs, "economics": x.economics,
                           "created_at": _iso(x.created_at), "updated_at": _iso(x.updated_at)}
                          for x in scenarios],
            "subscriptions": [{"provider": x.provider, "subscription_id": x.provider_subscription_id,
                               "plan": x.plan_key, "status": x.status,
                               "current_period_end": _iso(x.current_period_end),
                               "cancel_at_period_end": x.cancel_at_period_end,
                               "created_at": _iso(x.created_at)} for x in subs],
            "usage_totals": [{"kind": k, "events": int(c or 0), "input_tokens": int(i or 0),
                              "output_tokens": int(o or 0)} for k, c, i, o in usage],
            "pending_invites": [{"email": x.email, "role": x.role, "expires_at": _iso(x.expires_at)}
                                for x in invites],
        }


def export_json(org_id: int, actor_role: str) -> bytes:
    return json.dumps(export_org(org_id, actor_role), indent=2, ensure_ascii=False).encode("utf-8")


def delete_org(org_id: int, actor_role: str, confirm_name: str, gateway=None) -> None:
    """Permanently delete the organisation, its data, and members who belong nowhere else.

    Any subscription that could still charge the organisation is cancelled at the
    payment provider first; if that fails nothing is deleted.
    """
    from config.settings import get_settings
    from services import billing

    if actor_role != "owner":
        raise AccountError("Only the owner can delete the organisation.")
    with session_scope() as s:
        org = s.get(Organization, org_id)
        if org is None:
            raise AccountError("Organisation not found.")
        if (confirm_name or "").strip() != org.name:
            raise AccountError("Type the organisation's name exactly to confirm.")
        has_live = s.scalar(select(func.count(Subscription.id)).where(
            Subscription.org_id == org_id,
            Subscription.status.in_(billing.ACCESS_STATUSES | {"halted", "paused"}),
        )) or 0

    if has_live:
        if gateway is None and not get_settings().billing_configured:
            raise AccountError("This organisation has a live subscription, but billing isn't configured "
                               "here, so it can't be cancelled. Contact support.")
        try:
            billing.cancel_all_now(org_id, gateway)
        except billing.BillingError as e:
            raise AccountError(f"Couldn't cancel the subscription, so nothing was deleted: {e}") from e

    with session_scope() as s:
        user_ids = list(s.scalars(select(Membership.user_id).where(Membership.org_id == org_id)))
        s.execute(delete(Organization).where(Organization.id == org_id))  # cascades to org data
        s.flush()
        for uid in user_ids:
            left = s.scalar(select(func.count(Membership.id)).where(Membership.user_id == uid)) or 0
            if left == 0:
                s.execute(delete(User).where(User.id == uid))
