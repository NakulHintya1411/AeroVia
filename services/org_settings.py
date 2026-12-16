"""Organisation-wide preferences: cost defaults and onboarding state."""
from __future__ import annotations

from typing import Any

from config.constants import DEFAULT_COST_ASSUMPTIONS
from db import session_scope
from db.models import Organization
from services.accounts import AccountError

# key → (label, min, max). Percentages are stored as fractions (0.12 = 12%).
COST_FIELDS: dict[str, tuple[str, float, float]] = {
    "atf_price_inr_per_litre": ("ATF price (₹/litre)", 20.0, 400.0),
    "crew_cost_pct_of_revenue": ("Crew cost (share of revenue)", 0.0, 0.6),
    "maintenance_cost_per_flight_hour": ("Maintenance (₹/flight hour)", 0.0, 500_000.0),
    "airport_charges_per_sector": ("Airport charges (₹/sector)", 0.0, 1_000_000.0),
    "overhead_pct_of_revenue": ("Overhead (share of revenue)", 0.0, 0.6),
    "avg_yield_inr_per_km": ("Default yield (₹/RPK)", 0.5, 50.0),
    "usd_inr_rate": ("USD/INR rate", 40.0, 250.0),
}


def _settings(s, org_id: int) -> dict[str, Any]:
    org = s.get(Organization, org_id)
    if org is None:
        raise AccountError("Organisation not found.")
    return dict(org.settings or {})


def _write(s, org_id: int, data: dict[str, Any]) -> None:
    # Assign a new dict: SQLAlchemy doesn't track in-place JSON mutation.
    s.get(Organization, org_id).settings = data


def custom_cost_defaults(org_id: int) -> dict[str, float]:
    """Only the values the organisation has overridden."""
    with session_scope() as s:
        return dict(_settings(s, org_id).get("cost_defaults") or {})


def cost_defaults(org_id: int) -> dict[str, float]:
    """Industry benchmarks with the organisation's overrides applied."""
    return {**DEFAULT_COST_ASSUMPTIONS, **custom_cost_defaults(org_id)}


def save_cost_defaults(org_id: int, actor_role: str, values: dict[str, Any]) -> dict[str, float]:
    if actor_role not in ("owner", "admin"):
        raise AccountError("Only owners and admins can change organisation defaults.")
    clean: dict[str, float] = {}
    for key, raw in values.items():
        if key not in COST_FIELDS:
            continue
        label, lo, hi = COST_FIELDS[key]
        try:
            v = float(raw)
        except (TypeError, ValueError):
            raise AccountError(f"{label}: enter a number.")
        if not (lo <= v <= hi):
            raise AccountError(f"{label}: must be between {lo:g} and {hi:g}.")
        # Store only real overrides, so later benchmark updates still flow through.
        if abs(v - float(DEFAULT_COST_ASSUMPTIONS[key])) > 1e-9:
            clean[key] = v
    with session_scope() as s:
        data = _settings(s, org_id)
        data["cost_defaults"] = clean
        _write(s, org_id, data)
    return clean


def reset_cost_defaults(org_id: int, actor_role: str) -> None:
    save_cost_defaults(org_id, actor_role, {})


def get_flag(org_id: int, name: str) -> bool:
    with session_scope() as s:
        return bool(_settings(s, org_id).get(name))


def set_flag(org_id: int, name: str, value: bool) -> None:
    with session_scope() as s:
        data = _settings(s, org_id)
        data[name] = bool(value)
        _write(s, org_id, data)
