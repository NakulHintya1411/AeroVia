"""First-run "getting started" checklist, derived from what the organisation has done."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select

from db import session_scope
from db.models import Invitation, Membership, Scenario
from services import org_settings

DISMISSED_FLAG = "onboarding_dismissed"


@dataclass(frozen=True)
class Step:
    key: str
    title: str
    hint: str
    page: str  # page file to link to
    done: bool


def steps(org_id: int, sample_viewed: bool) -> list[Step]:
    with session_scope() as s:
        scenarios = s.scalar(select(func.count(Scenario.id)).where(Scenario.org_id == org_id)) or 0
        members = s.scalar(select(func.count(Membership.id)).where(Membership.org_id == org_id)) or 0
        invites = s.scalar(select(func.count(Invitation.id)).where(Invitation.org_id == org_id)) or 0
    custom_defaults = bool(org_settings.custom_cost_defaults(org_id))
    return [
        Step("sample", "Explore the sample network",
             "Pick an airline above and choose “Load Sample Data”.",
             "pages/0_Portfolio_Overview.py", sample_viewed or scenarios > 0),
        Step("scenario", "Build and save a route",
             "Model a route in Route Builder and click Save.",
             "pages/1_Route_Builder.py", scenarios > 0),
        Step("defaults", "Set your cost assumptions",
             "Enter your organisation's ATF, crew and overhead numbers once in Settings.",
             "pages/7_Settings.py", custom_defaults),
        Step("team", "Invite a teammate",
             "Create an invite link in Settings → Members.",
             "pages/7_Settings.py", members > 1 or invites > 0),
    ]


def should_show(org_id: int) -> bool:
    return not org_settings.get_flag(org_id, DISMISSED_FLAG)


def dismiss(org_id: int) -> None:
    org_settings.set_flag(org_id, DISMISSED_FLAG, True)
