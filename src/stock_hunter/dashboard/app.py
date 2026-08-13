"""Streamlit entrypoint. Launch with `stock-hunter dashboard`."""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

# Running under `streamlit run` bypasses the installed console script, so make sure the
# package is importable from a source checkout.
SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from stock_hunter.dashboard.views import detail, movers, ranking, themes  # noqa: E402

st.set_page_config(
    page_title="Stock Hunter",
    page_icon=":material/radar:",
    layout="wide",
    initial_sidebar_state="expanded",
)

# url_path is required here: every view's callable is named `render`, and Streamlit
# would otherwise infer the same pathname for all four and refuse to build the nav.
pages = st.navigation(
    [
        st.Page(
            ranking.render, title="Ranking", icon=":material/leaderboard:",
            url_path="ranking", default=True,
        ),
        st.Page(
            detail.render, title="Stock detail", icon=":material/query_stats:",
            url_path="detail",
        ),
        st.Page(themes.render, title="Themes", icon=":material/category:", url_path="themes"),
        st.Page(movers.render, title="Movers", icon=":material/trending_up:", url_path="movers"),
    ]
)

with st.sidebar:
    st.caption(
        "Automated screening of US micro/small-cap AI and quantum names. "
        "Not investment advice."
    )

pages.run()
