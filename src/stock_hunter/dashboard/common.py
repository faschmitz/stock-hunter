"""Shared dashboard helpers."""

from __future__ import annotations

import streamlit as st

from stock_hunter.dashboard import data

METRIC_HELP = {
    "composite": "Weighted blend of the pillars that had data, as a 0-100 percentile.",
    "quant": "Momentum, beta-adjusted alpha, volume anomaly, RSI shape, and\n"
             "volatility-adjusted return.",
    "fundamental": "Cash runway, dilution, revenue growth, gross margin, debt, insider buying.",
    "hype": "Reddit mention acceleration, sentiment, news spikes, search trend, days-to-cover.",
}

SUBMETRIC_HELP = {
    "momentum": "Blended 1m/3m/6m return z-score",
    "rel_strength": "Beta-adjusted alpha vs the benchmark basket",
    "vol_anomaly": "5-day volume vs its 60-day average",
    "high_52w": "Proximity to the 52-week high",
    "rsi_shape": "RSI scored on a tent peaking at 60",
    "vol_adj_ret": "3-month return per unit of volatility",
    "rev_growth": "TTM revenue growth year over year",
    "gross_margin": "TTM gross margin",
    "runway": "Quarters of cash at the current burn rate",
    "dilution": "Share count growth (inverted: less is better)",
    "debt": "Debt to assets (inverted: less is better)",
    "insider": "Net insider buying as a share of market cap",
    "reddit_z": "Mentions today vs this ticker's own 30-day baseline",
    "reddit_sent": "Upvote-weighted sentiment of those mentions",
    "st_vol_z": "StockTwits message volume vs its 14-day baseline",
    "st_bull": "Share of StockTwits messages tagged bullish",
    "news_z": "Article count today vs the 30-day baseline",
    "trends_slope": "Slope of 14-day Google search interest",
    "squeeze": "Days to cover from FINRA short interest",
}


def demo_banner() -> None:
    """Loud, unmissable warning when the database holds synthetic fixtures.

    Fabricated tickers in a finance dashboard look exactly like real ones. Every page
    calls this before rendering anything else.
    """
    if not data.is_demo_database():
        return
    st.error(
        "**DADOS SINTÉTICOS — NÃO SÃO COTAÇÕES REAIS.** Os tickers com prefixo `DEMO-` são "
        "séries de preço geradas artificialmente para testar a interface. Não existem no "
        "mercado, não pesquise por eles e não tome nenhuma decisão com base nesta tela. "
        "Rode `stock-hunter demo --clear` e depois `stock-hunter scan` para usar dados reais.",
        icon=":material/warning:",
    )


def pick_scan_date() -> str | None:
    demo_banner()
    dates = data.scan_dates()
    if not dates:
        empty_state(
            "No scans stored yet. Run `stock-hunter scan` from the project directory first."
        )
        return None
    if len(dates) == 1:
        return dates[0]
    return st.sidebar.selectbox("Scan date", dates, index=0)


def theme_options(frame) -> list[str]:
    found: set[str] = set()
    for themes in frame["themes"]:
        found.update(themes or [])
    return sorted(found)


def empty_state(message: str) -> None:
    st.info(message, icon=":material/info:")


def score_badge(label: str, value, help_text: str = "") -> None:
    display = "-" if value is None or value != value else f"{float(value):.0f}"
    st.metric(label, display, help=help_text)
