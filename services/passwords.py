"""Password reset, email verification and password change.

Tokens are random, single-use and stored only as SHA-256 hashes (email_tokens).
Reset links last RESET_MINUTES; verification links VERIFY_DAYS. Requests are
rate-limited per user, and asking for a reset never reveals whether an email
address has an account.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy import func, select, update

from db import session_scope
from db.models import EmailToken, User, utcnow
from services import accounts, email, sessions
from services.accounts import AccountError

RESET_MINUTES = 60
VERIFY_DAYS = 7
MAX_EMAILS_PER_HOUR = 3


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _recent_count(s, user_id: int, purpose: str) -> int:
    since = utcnow() - timedelta(hours=1)
    return s.scalar(select(func.count(EmailToken.id)).where(
        EmailToken.user_id == user_id, EmailToken.purpose == purpose, EmailToken.created_at >= since)) or 0


def _issue(s, user_id: int, purpose: str, ttl: timedelta) -> str:
    token = secrets.token_urlsafe(32)
    s.add(EmailToken(user_id=user_id, purpose=purpose, token_hash=_hash(token), expires_at=utcnow() + ttl))
    return token


def _valid(s, token: Optional[str], purpose: str) -> Optional[EmailToken]:
    if not token or len(token) > 200:
        return None
    row = s.scalar(select(EmailToken).where(EmailToken.token_hash == _hash(token), EmailToken.purpose == purpose))
    if row is None or row.used_at is not None or accounts._as_utc(row.expires_at) <= utcnow():
        return None
    return row


# ── Password reset ────────────────────────────────────────────────────────────

def request_reset(email_address: str, base_url: str) -> None:
    """Email a reset link if the address has an active account. Always looks the same to the caller."""
    from config.settings import get_settings

    if not get_settings().email_configured:
        raise email.EmailNotConfigured("Password reset by email isn't set up on this server yet.")
    address = accounts.normalise_email(email_address)
    with session_scope() as s:
        user = s.scalar(select(User).where(User.email == address, User.is_active.is_(True)))
        if user is None or _recent_count(s, user.id, "reset") >= MAX_EMAILS_PER_HOUR:
            return
        token = _issue(s, user.id, "reset", timedelta(minutes=RESET_MINUTES))
        name, to = user.name, user.email
    link = f"{base_url}/?reset={token}"
    email.send(to, "Reset your AeroVia password",
               f"Hi {name},\n\nSomeone asked to reset the password for your AeroVia account. "
               f"Use this link within {RESET_MINUTES} minutes:\n\n{link}\n\n"
               "If it wasn't you, ignore this email. Your password won't change.",
               idempotency_key=f"reset-{_hash(token)[:32]}")


def reset_email_for(token: Optional[str]) -> Optional[str]:
    """The account email a valid reset link belongs to, for the reset screen."""
    with session_scope() as s:
        row = _valid(s, token, "reset")
        return s.get(User, row.user_id).email if row else None


def reset_password(token: str, new_password: str) -> None:
    accounts.validate_password(new_password)
    with session_scope() as s:
        row = _valid(s, token, "reset")
        if row is None:
            raise AccountError("This reset link is invalid, expired or already used. Request a new one.")
        user = s.get(User, row.user_id)
        user.password_hash = accounts.hash_password(new_password)
        user.failed_login_count = 0
        user.locked_until = None
        if user.email_verified_at is None:
            user.email_verified_at = utcnow()  # they proved they read this inbox
        now = utcnow()
        s.execute(update(EmailToken).where(EmailToken.user_id == user.id, EmailToken.purpose == "reset",
                                           EmailToken.used_at.is_(None)).values(used_at=now))
        user_id = user.id
    sessions.revoke_all(user_id)  # sign out everywhere


# ── Email verification ────────────────────────────────────────────────────────

def send_verification(user_id: int, base_url: str) -> bool:
    """Email a verification link. Returns False if rate-limited or already verified."""
    with session_scope() as s:
        user = s.get(User, user_id)
        if user is None or user.email_verified_at is not None or _recent_count(s, user_id, "verify") >= MAX_EMAILS_PER_HOUR:
            return False
        token = _issue(s, user_id, "verify", timedelta(days=VERIFY_DAYS))
        name, to = user.name, user.email
    link = f"{base_url}/?verify={token}"
    email.send(to, "Confirm your email for AeroVia",
               f"Hi {name},\n\nPlease confirm this is your email address for AeroVia:\n\n{link}\n\n"
               f"The link works for {VERIFY_DAYS} days. If you didn't create an AeroVia account, ignore this email.",
               idempotency_key=f"verify-{_hash(token)[:32]}")
    return True


def verify(token: Optional[str]) -> Optional[str]:
    """Mark the email verified. Returns the address, or None if the link is invalid."""
    with session_scope() as s:
        row = _valid(s, token, "verify")
        if row is None:
            return None
        row.used_at = utcnow()
        user = s.get(User, row.user_id)
        if user.email_verified_at is None:
            user.email_verified_at = utcnow()
        return user.email


def is_verified(user_id: int) -> bool:
    with session_scope() as s:
        user = s.get(User, user_id)
        return bool(user and user.email_verified_at)


# ── Change password (signed in) ───────────────────────────────────────────────

def change_password(user_id: int, current: str, new: str, keep_token: Optional[str] = None) -> None:
    """Change the password and sign out every other session."""
    accounts.validate_password(new)
    with session_scope() as s:
        user = s.get(User, user_id)
        if user is None or not accounts._check(current or "", user.password_hash):
            raise AccountError("Your current password is incorrect.")
        if current == new:
            raise AccountError("Choose a password different from your current one.")
        user.password_hash = accounts.hash_password(new)
    sessions.revoke_all(user_id, except_token=keep_token)
