"""Building absolute links back to the app (invites, password reset, email verification)."""
from __future__ import annotations

import streamlit as st

from config.settings import get_settings


def base_url() -> str:
    """AEROVIA_PUBLIC_URL if set, else the address the browser is using."""
    configured = get_settings().public_url
    if configured:
        return configured
    try:
        h = st.context.headers
        host = h.get("X-Forwarded-Host") or h.get("Host") or "localhost:8501"
        proto = h.get("X-Forwarded-Proto") or ("http" if host.startswith(("localhost", "127.")) else "https")
        return f"{proto}://{host}"
    except Exception:
        return "http://localhost:8501"
