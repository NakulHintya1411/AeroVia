"""Invite links for joining an organisation.

Owners and admins create a link (optionally locked to one email address). The
link carries a random token; only its hash is stored. Links expire after
INVITE_DAYS, work once, and can be revoked. Invites work even when public
sign-up is closed.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy import select

from db import session_scope
from db.models import Invitation, Membership, Organization, User, utcnow
from services import accounts
from services.accounts import AccountError, SessionUser

INVITE_DAYS = 7
ROLES = ("member", "admin")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _can_invite(actor_role: str, role: str) -> bool:
    if actor_role == "owner":
        return role in ROLES
    if actor_role == "admin":
        return role == "member"
    return False


def seats(org_id: int) -> dict:
    """Seat usage: members, pending invites and the plan's limit (None = unlimited)."""
    from sqlalchemy import func

    from config.plans import get_plan
    from services import billing

    now = utcnow()
    with session_scope() as s:
        org = s.get(Organization, org_id)
        plan = get_plan(billing.effective_plan_key(s, org) if org else None)
        members = s.scalar(select(func.count(Membership.id)).where(Membership.org_id == org_id)) or 0
        pending = [i for i in s.scalars(select(Invitation).where(
            Invitation.org_id == org_id, Invitation.accepted_at.is_(None), Invitation.revoked_at.is_(None)))
            if accounts._as_utc(i.expires_at) > now]
    return {"members": members, "pending": len(pending), "limit": plan.max_members, "plan": plan.label}


def _seat_error(info: dict, joining: bool) -> AccountError:
    if joining:
        return AccountError("This organisation has no free seats right now. Ask its owner to upgrade "
                            "or remove someone, then use your invite again.")
    return AccountError(f"Your {info['plan']} plan includes {info['limit']} seat(s), and they're all used or "
                        "reserved by pending invites. Revoke an invite, remove someone, or upgrade to add people.")


def create(org_id: int, actor_user_id: int, actor_role: str, role: str = "member",
           email: Optional[str] = None) -> str:
    """Create an invite and return its token (shown to the inviter once)."""
    if role not in ROLES:
        raise AccountError("Choose a role: member or admin.")
    if not _can_invite(actor_role, role):
        raise AccountError("You don't have permission to send that invite.")
    email = accounts.validate_email(email) if (email or "").strip() else None
    info = seats(org_id)
    if info["limit"] is not None and info["members"] + info["pending"] >= info["limit"]:
        raise _seat_error(info, joining=False)
    token = secrets.token_urlsafe(24)
    with session_scope() as s:
        if email and s.scalar(select(User.id).where(User.email == email)) is not None:
            raise AccountError("Someone with this email already has an AeroVia account.")
        s.add(Invitation(org_id=org_id, email=email, role=role, token_hash=_hash(token),
                         created_by=actor_user_id, expires_at=utcnow() + timedelta(days=INVITE_DAYS)))
    return token


def list_pending(org_id: int) -> list[dict]:
    now = utcnow()
    with session_scope() as s:
        rows = s.scalars(select(Invitation).where(
            Invitation.org_id == org_id, Invitation.accepted_at.is_(None), Invitation.revoked_at.is_(None)
        ).order_by(Invitation.id.desc()))
        return [{"id": r.id, "email": r.email, "role": r.role, "created_at": r.created_at,
                 "expires_at": accounts._as_utc(r.expires_at)}
                for r in rows if accounts._as_utc(r.expires_at) > now]


def revoke(org_id: int, invite_id: int, actor_role: str) -> None:
    if actor_role not in ("owner", "admin"):
        raise AccountError("You don't have permission to revoke invites.")
    with session_scope() as s:
        inv = s.scalar(select(Invitation).where(Invitation.id == invite_id, Invitation.org_id == org_id))
        if inv is not None and inv.accepted_at is None:
            inv.revoked_at = utcnow()


def _valid(s, token: Optional[str]) -> Optional[Invitation]:
    if not token or len(token) > 200:
        return None
    inv = s.scalar(select(Invitation).where(Invitation.token_hash == _hash(token)))
    if inv is None or inv.accepted_at or inv.revoked_at or accounts._as_utc(inv.expires_at) <= utcnow():
        return None
    return inv


def lookup(token: Optional[str]) -> Optional[dict]:
    """Details of a usable invite, for the "join" screen; None if invalid/expired/used."""
    with session_scope() as s:
        inv = _valid(s, token)
        if inv is None:
            return None
        org = s.get(Organization, inv.org_id)
        return {"org_name": org.name, "role": inv.role, "email": inv.email}


def accept(token: str, email: str, name: str, password: str) -> SessionUser:
    """Create the invited person's account and add them to the organisation."""
    email = accounts.validate_email(email)
    name = (name or "").strip()
    if not name:
        raise AccountError("Enter your name.")
    if len(name) > 120:
        raise AccountError("Name must be 120 characters or fewer.")
    accounts.validate_password(password)

    with session_scope() as s:
        inv = _valid(s, token)
        if inv is None:
            raise AccountError("This invite link is invalid, expired or already used.")
        org_id = inv.org_id
    info = seats(org_id)
    # This invite already reserved a seat when created; only refuse if members alone fill the plan
    # (e.g. the plan dropped after the invite was sent).
    if info["limit"] is not None and info["members"] >= info["limit"]:
        raise _seat_error(info, joining=True)

    with session_scope() as s:
        inv = _valid(s, token)
        if inv is None:
            raise AccountError("This invite link is invalid, expired or already used.")
        if inv.email and inv.email != email:
            raise AccountError("This invite is for a different email address.")
        if s.scalar(select(User.id).where(User.email == email)) is not None:
            raise AccountError("An account with this email already exists. "
                               "Joining a second organisation isn't supported yet.")
        user = User(email=email, name=name, password_hash=accounts.hash_password(password))
        s.add(user)
        s.flush()
        s.add(Membership(user_id=user.id, org_id=inv.org_id, role=inv.role))
        inv.accepted_at = utcnow()
        s.flush()
        org = s.get(Organization, inv.org_id)
        from services import billing

        return SessionUser(user.id, user.email, user.name, org.id, org.name, inv.role,
                           billing.effective_plan_key(s, org))
