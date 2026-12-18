""""Stay signed in" sessions.

The browser keeps a random token in a cookie; the database keeps only its
SHA-256 hash, so a database leak doesn't hand out working sessions. Sessions
expire, are revoked on sign-out, and stop working as soon as the user loses
access to the organisation (checked via accounts.refresh on every use).
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy import select, update

from db import session_scope
from db.models import UserSession, utcnow

COOKIE_NAME = "aerovia_session"
SESSION_DAYS = 30


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _as_utc(dt):
    from services.accounts import _as_utc as conv

    return conv(dt)


def create(user_id: int, org_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with session_scope() as s:
        s.add(UserSession(user_id=user_id, org_id=org_id, token_hash=_hash(token),
                          expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    return token


def resolve(token: Optional[str]):
    """Return the SessionUser for a valid token, else None."""
    from services import accounts

    if not token or len(token) > 200:
        return None
    now = utcnow()
    with session_scope() as s:
        row = s.scalar(select(UserSession).where(UserSession.token_hash == _hash(token)))
        if row is None or row.revoked_at is not None or _as_utc(row.expires_at) <= now:
            return None
        row.last_used_at = now
        user_id, org_id = row.user_id, row.org_id
    return accounts.refresh(user_id, org_id)


def revoke(token: Optional[str]) -> None:
    if not token:
        return
    with session_scope() as s:
        s.execute(update(UserSession)
                  .where(UserSession.token_hash == _hash(token), UserSession.revoked_at.is_(None))
                  .values(revoked_at=utcnow()))


def revoke_all(user_id: int, org_id: Optional[int] = None, except_token: Optional[str] = None) -> None:
    """Sign a user out everywhere (optionally only for one organisation, or keeping one session)."""
    with session_scope() as s:
        q = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        if org_id is not None:
            q = q.where(UserSession.org_id == org_id)
        if except_token:
            q = q.where(UserSession.token_hash != _hash(except_token))
        s.execute(q.values(revoked_at=utcnow()))
