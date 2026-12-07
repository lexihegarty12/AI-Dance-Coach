import streamlit as st

from app_state import account_export_json, delete_local_account_data, initialize_account_state
from ui import inject_app_styles

inject_app_styles()


initialize_account_state()
profile = st.session_state.account_profile

st.title("My account")
st.write("Manage privacy and local data.")

is_logged_in = bool(getattr(st.user, "is_logged_in", False))
if is_logged_in:
    identity = getattr(st.user, "email", None) or getattr(st.user, "name", None) or "Signed-in user"
    st.success(f"Signed in as {identity}")
else:
    st.info(
        "Local demo mode is active. Your settings are available during this browser session only. "
        "Secure cross-session accounts will be enabled after an OIDC provider and database are connected.",
    )

st.subheader("Privacy and data")
profile["retain_videos"] = st.checkbox(
    "Keep uploaded videos for future progress comparisons",
    value=profile["retain_videos"],
    help="This preference will control persistent video storage once an account database is connected.",
)
profile["share_for_product_improvement"] = st.checkbox(
    "Allow anonymized results to support product improvement",
    value=profile["share_for_product_improvement"],
)
st.session_state.account_profile = profile

with st.container(border=True):
    st.subheader("Your data")
    st.write(f"Review history items: {len(st.session_state.review_history)}")
    st.download_button(
        "Export my data",
        data=account_export_json(),
        file_name="ballet_technique_platform_account.json",
        mime="application/json",
    )

with st.expander("Delete local account data", expanded=False):
    st.warning("This removes the profile, saved plans, review history, and bookmarks from this session.")
    if st.button("Delete local data", type="secondary"):
        delete_local_account_data()
        st.success("Local account data deleted.")
        st.rerun()
