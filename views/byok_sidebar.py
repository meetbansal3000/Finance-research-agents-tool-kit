"""Private per-user BYOK API Key sidebar panel with direct clickable signup URLs."""

from __future__ import annotations

import streamlit as st

from tools.user_key_vault import (
    BYOK_PROVIDERS,
    clear_user_keys,
    load_user_keys,
    mask_key_hint,
    save_user_keys,
)


def render_byok_sidebar(username: str) -> None:
    """Render a strictly isolated per-user API key panel inside st.sidebar."""
    clean_user = (username or "").strip()
    if not clean_user:
        return

    loaded_flag = f"_byok_loaded_{clean_user}"
    if not st.session_state.get(loaded_flag):
        saved = load_user_keys(clean_user)
        st.session_state["_byok_user_keys"] = dict(saved)
        for k, v in saved.items():
            st.session_state[f"_user_secret_{k}"] = v
        st.session_state[loaded_flag] = True

    active_keys = dict(st.session_state.get("_byok_user_keys") or {})
    configured_count = sum(1 for v in active_keys.values() if str(v or "").strip())

    with st.sidebar.expander(f"🔑 My API Keys ({configured_count} saved)", expanded=False):
        st.caption(
            "Keys are encrypted per-user and never visible to other users or saved to `.env`. "
            "Leave a box blank to keep your saved key."
        )
        with st.form("_meridian_byok_form", clear_on_submit=True):
            entered: dict[str, str] = {}
            for prov in BYOK_PROVIDERS:
                env_name = prov["env"]
                existing = active_keys.get(env_name, "")
                status = f" — Saved ({mask_key_hint(existing)})" if existing else ""
                is_secret = env_name != "SEC_EDGAR_USER_AGENT"
                entered[env_name] = st.text_input(
                    f"{prov['label']}{status}",
                    value="",
                    type="password" if is_secret else "default",
                    placeholder="Paste key..." if not existing else "Saved (enter new value to replace)",
                    help=f"{prov['desc']} ({prov['tier']})",
                    key=f"_byok_in_{env_name}",
                )
                st.markdown(
                    f"<div style='margin-top:-10px;margin-bottom:8px;font-size:0.75rem;'>"
                    f"<a href='{prov['url']}' target='_blank' rel='noopener noreferrer'>"
                    f"↗ Get {prov['tier']} key</a> &middot; <code>{env_name}</code></div>",
                    unsafe_allow_html=True,
                )

            c_save, c_clear = st.columns(2)
            save_clicked = c_save.form_submit_button("Save My Keys", use_container_width=True)
            clear_clicked = c_clear.form_submit_button("Clear All", use_container_width=True)

        if save_clicked:
            merged = dict(active_keys)
            for env_name, val in entered.items():
                if val and val.strip():
                    merged[env_name] = val.strip()
            ok, msg = save_user_keys(clean_user, merged)
            if ok:
                st.session_state["_byok_user_keys"] = merged
                for k, v in merged.items():
                    st.session_state[f"_user_secret_{k}"] = v
                st.success(msg)
                st.rerun()
        elif clear_clicked:
            clear_user_keys(clean_user)
            for k in list(active_keys.keys()):
                st.session_state.pop(f"_user_secret_{k}", None)
            st.session_state["_byok_user_keys"] = {}
            st.info("Cleared all saved keys for your account.")
            st.rerun()
