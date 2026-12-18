"""Settings — user preferences, API config, data management."""
import streamlit as st
import sys, os
_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _root)

st.set_page_config(page_title="AeroVia · Settings", page_icon="✈", layout="wide")

from dashboard._shared.ui import inject_css, sidebar_logo, page_header, section
from dashboard._shared.styles import COLORS
from dashboard.utils.auth import require_auth, show_user_menu, logout
inject_css()
user = require_auth()

import html
from config.plans import get_plan
from config.settings import get_settings
from services import accounts, usage

plan = get_plan(user.plan)
esc = html.escape

with st.sidebar:
    sidebar_logo()
    show_user_menu()
    st.markdown('<div class="sidebar-footer"><div class="sidebar-version">v2.0 · Indian Aviation</div></div>',
                unsafe_allow_html=True)

page_header("Configuration", "Settings",
            "Manage your account, organisation, usage, cost defaults, and saved data.")

C = COLORS

# ── Account ───────────────────────────────────────────────────────────────────
section("Account")
a1, a2, a3 = st.columns(3)
with a1:
    st.markdown(f"""
    <div class="kpi-card">
        <div class="kpi-label">Signed in as</div>
        <div class="kpi-value" style="font-size:18px">{esc(user.name)}</div>
        <div class="kpi-sub">{esc(user.email)}</div>
    </div>""", unsafe_allow_html=True)
with a2:
    st.markdown(f"""
    <div class="kpi-card">
        <div class="kpi-label">Organisation</div>
        <div class="kpi-value" style="font-size:18px">{esc(user.org_name)}</div>
        <div class="kpi-sub">Your role: {esc(user.role.title())}</div>
    </div>""", unsafe_allow_html=True)
with a3:
    scen_limit = "Unlimited" if plan.max_scenarios is None else f"{plan.max_scenarios}"
    st.markdown(f"""
    <div class="kpi-card kv-accent">
        <div class="kpi-label">Plan</div>
        <div class="kpi-value" style="font-size:18px">{esc(plan.label)}</div>
        <div class="kpi-sub">{scen_limit} scenarios · {plan.ai_messages_per_month or "Unlimited"} AI messages/month</div>
    </div>""", unsafe_allow_html=True)

st.markdown("<br>", unsafe_allow_html=True)
st.page_link("pages/8_Billing.py", label="Manage plan & billing →")

from dashboard.utils.dates import fmt_date
from dashboard.utils.urls import base_url as _base_url
from services import email as email_service
from services import invitations, passwords
from services.accounts import AccountError

# Email confirmation
if passwords.is_verified(user.user_id):
    st.caption(f"✓ {esc(user.email)} is confirmed.")
else:
    v1, v2 = st.columns([4, 1.6])
    v1.markdown(f"<span style='color:var(--text-3)'>Your email {esc(user.email)} isn't confirmed yet.</span>",
                unsafe_allow_html=True)
    if v2.button("Send confirmation email", key="resend_verify", use_container_width=True):
        try:
            sent = passwords.send_verification(user.user_id, _base_url())
            st.success("Sent. Check your inbox for the confirmation link." if sent else
                       "A link was sent recently. Please check your inbox, or try again in an hour.")
        except email_service.EmailNotConfigured:
            st.error("Email isn't set up on this server yet.")
        except email_service.EmailError as e:
            st.error(str(e))

with st.expander("Change password", expanded=False):
    with st.form("change_pw", clear_on_submit=True):
        cur = st.text_input("Current password", type="password")
        new = st.text_input("New password", type="password",
                            help=f"At least {accounts.MIN_PASSWORD_LENGTH} characters")
        new2 = st.text_input("Confirm new password", type="password")
        change = st.form_submit_button("Change password")
    if change:
        if new != new2:
            st.error("New passwords don't match.")
        else:
            try:
                passwords.change_password(user.user_id, cur, new, keep_token=st.session_state.get("session_token"))
                st.success("Password changed. Other devices have been signed out.")
            except AccountError as e:
                st.error(str(e))

if st.button("Sign Out of AeroVia", key="settings_logout"):
    logout()

# ── Members ───────────────────────────────────────────────────────────────────
is_admin = user.role in ("owner", "admin")

section("Members")
_seat = invitations.seats(user.org_id)
if _seat["limit"] is None:
    st.caption(f"{_seat['members']} member(s) · unlimited seats on {_seat['plan']}")
else:
    st.caption(f"{_seat['members']} of {_seat['limit']} seat(s) used on {_seat['plan']}"
               + (f" · {_seat['pending']} reserved by pending invites" if _seat["pending"] else ""))
members = accounts.list_members(user.org_id)
for m in members:
    mc1, mc2, mc3, mc4 = st.columns([3, 4, 2, 1.4])
    mc1.markdown(f"**{esc(m['name'])}**" + (" (you)" if m["user_id"] == user.user_id else ""))
    mc2.markdown(f"<span style='color:var(--text-3)'>{esc(m['email'])}</span>", unsafe_allow_html=True)
    mc3.markdown(m["role"].title())
    removable = m["user_id"] != user.user_id and (
        (user.role == "owner" and m["role"] != "owner") or (user.role == "admin" and m["role"] == "member"))
    if removable and mc4.button("Remove", key=f"rm_{m['user_id']}"):
        st.session_state["confirm_remove"] = m["user_id"]
    if st.session_state.get("confirm_remove") == m["user_id"]:
        st.warning(f"Remove {m['name']} from {user.org_name}? They'll lose access immediately.")
        cr1, cr2, _ = st.columns([1.2, 1, 5])
        if cr1.button("Yes, remove", key=f"rm_yes_{m['user_id']}"):
            try:
                accounts.remove_member(user.org_id, user.user_id, user.role, m["user_id"])
                st.session_state.pop("confirm_remove", None)
                st.rerun()
            except AccountError as e:
                st.error(str(e))
        if cr2.button("Cancel", key=f"rm_no_{m['user_id']}"):
            st.session_state.pop("confirm_remove", None)
            st.rerun()

if is_admin:
    st.markdown("<br>", unsafe_allow_html=True)
    with st.expander("Invite a teammate", expanded=False):
        with st.form("invite_form", clear_on_submit=True):
            ic1, ic2 = st.columns([3, 1.4])
            inv_email = ic1.text_input("Email (optional)", placeholder="Leave empty for a link anyone can use once")
            role_options = ["member", "admin"] if user.role == "owner" else ["member"]
            inv_role = ic2.selectbox("Role", role_options, format_func=str.title)
            make = st.form_submit_button("Create invite link")
        if make:
            try:
                token = invitations.create(user.org_id, user.user_id, user.role, inv_role, inv_email)
                st.session_state["new_invite_link"] = f"{_base_url()}/?invite={token}"
            except AccountError as e:
                st.error(str(e))
        link = st.session_state.get("new_invite_link")
        if link:
            st.success(f"Invite created. Send this link to your teammate. It works once and expires in "
                       f"{invitations.INVITE_DAYS} days, and it won't be shown again.")
            st.code(link, language=None)

    pending = invitations.list_pending(user.org_id)
    if pending:
        st.caption("Pending invites")
        for inv in pending:
            pc1, pc2, pc3 = st.columns([5, 3, 1.4])
            pc1.markdown(esc(inv["email"] or "Anyone with the link"))
            pc2.markdown(f"{inv['role'].title()} · expires {fmt_date(inv['expires_at'], year=False)}")
            if pc3.button("Revoke", key=f"rv_{inv['id']}"):
                invitations.revoke(user.org_id, inv["id"], user.role)
                st.rerun()
else:
    st.caption("Ask your organisation's owner or an admin to invite teammates.")

# ── AI Analyst usage ──────────────────────────────────────────────────────────
section("AI Analyst")
settings = get_settings()
quota = usage.ai_quota(user.org_id)
u1, u2 = st.columns(2)
with u1:
    limit_txt = "Unlimited" if quota.limit is None else f"of {quota.limit}"
    st.markdown(f"""
    <div class="kpi-card {'kv-negative' if quota.exhausted else ''}">
        <div class="kpi-label">Messages this month</div>
        <div class="kpi-value">{quota.used}</div>
        <div class="kpi-sub">{limit_txt} · resets on the 1st</div>
    </div>""", unsafe_allow_html=True)
with u2:
    status = "Ready" if settings.ai_configured else "Not configured"
    st.markdown(f"""
    <div class="kpi-card">
        <div class="kpi-label">Status</div>
        <div class="kpi-value" style="font-size:18px">{status}</div>
        <div class="kpi-sub">Model: {esc(settings.claude_model)}</div>
    </div>""", unsafe_allow_html=True)

# ── Default Cost Assumptions ──────────────────────────────────────────────────
section("Default Cost Assumptions")
from services import org_settings

st.markdown('<div class="info-panel">Your organisation\'s starting values in Route Builder and Route Comparison, '
            'shared by everyone in the organisation. Any route can still override them.</div>',
            unsafe_allow_html=True)
st.markdown("<br>", unsafe_allow_html=True)

d = org_settings.cost_defaults(user.org_id)
custom = org_settings.custom_cost_defaults(user.org_id)
with st.form("cost_defaults_form"):
    c1, c2, c3 = st.columns(3)
    with c1:
        atf = st.number_input("ATF Price (₹/litre)", value=float(d["atf_price_inr_per_litre"]), step=1.0,
                              format="%.2f", disabled=not is_admin,
                              help="Leave at the benchmark to use the live IOCL price in Route Builder")
        crew = st.number_input("Crew Cost (% of revenue)", value=float(d["crew_cost_pct_of_revenue"]) * 100,
                               step=0.5, format="%.1f", disabled=not is_admin)
    with c2:
        maint = st.number_input("Maintenance (₹/flight hr)", value=float(d["maintenance_cost_per_flight_hour"]),
                                step=500.0, disabled=not is_admin)
        airport = st.number_input("Airport Charges (₹/sector)", value=float(d["airport_charges_per_sector"]),
                                  step=500.0, disabled=not is_admin)
    with c3:
        overhead = st.number_input("Overhead (% of revenue)", value=float(d["overhead_pct_of_revenue"]) * 100,
                                   step=0.5, format="%.1f", disabled=not is_admin)
        yld = st.number_input("Default Yield (₹/RPK)", value=float(d["avg_yield_inr_per_km"]), step=0.1,
                              format="%.2f", disabled=not is_admin)
        fx = st.number_input("USD/INR Rate", value=float(d["usd_inr_rate"]), step=0.5, format="%.2f",
                             disabled=not is_admin)
    save_defaults = st.form_submit_button("Save organisation defaults", disabled=not is_admin)
if save_defaults:
    try:
        org_settings.save_cost_defaults(user.org_id, user.role, {
            "atf_price_inr_per_litre": atf, "crew_cost_pct_of_revenue": crew / 100,
            "maintenance_cost_per_flight_hour": maint, "airport_charges_per_sector": airport,
            "overhead_pct_of_revenue": overhead / 100, "avg_yield_inr_per_km": yld, "usd_inr_rate": fx,
        })
        st.success("Saved. Route Builder and Route Comparison now start from these values.")
    except AccountError as e:
        st.error(str(e))
if custom:
    st.caption(f"{len(custom)} value(s) differ from the industry benchmarks.")
    if is_admin and st.button("Reset to industry benchmarks"):
        org_settings.reset_cost_defaults(user.org_id, user.role)
        st.rerun()
if not is_admin:
    st.caption("Only owners and admins can change these.")

# ── Data & Scenarios ──────────────────────────────────────────────────────────
section("Data & Scenarios")
from economics.scenario_store import list_scenarios, delete_scenario, clear_scenarios

saved = list_scenarios()
limit = plan.max_scenarios
near_full = limit is not None and len(saved) >= limit - 1
sc1, sc2 = st.columns(2)
with sc1:
    st.markdown(f"""
    <div class="kpi-card">
        <div class="kpi-label">Saved Scenarios</div>
        <div class="kpi-value">{len(saved)}</div>
        <div class="kpi-sub">Shared with everyone in {esc(user.org_name)}</div>
    </div>""", unsafe_allow_html=True)
with sc2:
    st.markdown(f"""
    <div class="kpi-card {'kv-negative' if near_full else ''}">
        <div class="kpi-label">Storage Used</div>
        <div class="kpi-value">{len(saved)}/{'∞' if limit is None else limit}</div>
        <div class="kpi-sub">{'Almost full — delete or upgrade to save more' if near_full else 'Space available'}</div>
    </div>""", unsafe_allow_html=True)

if saved:
    st.markdown("<br>", unsafe_allow_html=True)
    st.caption("Saved scenarios:")
    for i, sc in enumerate(saved):
        c1, c2 = st.columns([5, 1])
        with c1:
            st.markdown(f"<div style='font-size:13px;color:var(--text-2);padding:4px 0'>{esc(sc)}</div>",
                        unsafe_allow_html=True)
        with c2:
            if st.button("✕", key=f"del_{i}", help=f"Delete {sc}"):
                delete_scenario(sc)
                st.rerun()

    if user.role in ("owner", "admin"):
        if st.button("Clear All Scenarios", key="clear_all"):
            clear_scenarios()
            st.rerun()

# ── Your data ─────────────────────────────────────────────────────────────────
from services import account_data

section("Your Data")
if is_admin:
    if st.button("Prepare data export"):
        try:
            st.session_state["export_bytes"] = account_data.export_json(user.org_id, user.role)
        except AccountError as e:
            st.error(str(e))
    if st.session_state.get("export_bytes"):
        st.download_button("↓ Download organisation data (JSON)", st.session_state["export_bytes"],
                           file_name="aerovia_export.json", mime="application/json")
        st.caption("Includes members, saved scenarios, settings, subscriptions and usage totals. "
                   "Passwords and access tokens are never exported.")

with st.expander("Danger zone", expanded=False):
    if user.role == "owner":
        st.markdown(f"**Delete {esc(user.org_name)}.** This permanently deletes the organisation, all saved "
                    "scenarios and settings, and the accounts of members who don't belong to another "
                    "organisation. Any paid subscription is cancelled immediately at Razorpay first. "
                    "This can't be undone.")
        confirm = st.text_input("Type the organisation's name to confirm", key="delete_confirm")
        if st.button("Delete organisation permanently", disabled=confirm.strip() != user.org_name):
            try:
                account_data.delete_org(user.org_id, user.role, confirm)
                logout()
            except AccountError as e:
                st.error(str(e))
    else:
        st.markdown(f"**Leave {esc(user.org_name)}.** You'll lose access straight away. If you don't belong "
                    "to another organisation, your AeroVia account is deleted too.")
        sure = st.checkbox("I understand", key="leave_confirm")
        if st.button("Leave organisation", disabled=not sure):
            try:
                accounts.leave_org(user.org_id, user.user_id, user.role)
                logout()
            except AccountError as e:
                st.error(str(e))

# ── About ─────────────────────────────────────────────────────────────────────
section("About AeroVia")
st.markdown("""
<div class="info-panel">
    <strong>AeroVia v2.0</strong> · Route Profitability Simulator for Indian Aviation
    <br><br>
    Built with Python · Streamlit · Plotly · Anthropic Claude API
    <br>
    Data: DGCA traffic statistics · IOCL ATF pricing · 2026 airline destination networks
    <br><br>
    <strong>Pages:</strong> Portfolio Overview · Route Builder · Scenario Lab ·
    ML Forecasts · AI Analyst · Route Comparison · P&L Dashboard · Settings · Billing
    <br><br>
    <a href="https://github.com/NakulHintya1411/AeroVia" target="_blank"
       style="color:var(--accent);font-weight:600;text-decoration:none">
        github.com/NakulHintya1411/AeroVia ↗
    </a>
</div>
""", unsafe_allow_html=True)
