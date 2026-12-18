"""Cross-sectional rank, IDR liquidity, sector relative strength, and breadth.

Shared between offline retraining (scripts/retrain_pipeline_offline.py),
feature building (src/features/build_features.py), and live serving
(src/scheduler/daily_scheduler.py, src/screener.py) so train and serve compute
identical feature distributions without skew.
"""

import numpy as np
import pandas as pd

from src.agents.ihsg_macro_agent import get_ticker_sector

CROSS_SECTIONAL_COLS = [
    "Log_Value_IDR",
    "Volatility_Norm_Return_5d",
    "CS_Rank_Return_5d",
    "CS_Rank_RVOL",
    "CS_Rank_RSI_14",
    "CS_Rank_Value_IDR",
    "Sector_Rel_Return_5d",
    "Market_Breadth_5d",
]


def add_cross_sectional_features(df: pd.DataFrame) -> pd.DataFrame:
    """Add IDR liquidity, vol-norm momentum, daily ranks, sector RS, and breadth.

    Expects ``df`` indexed by Date (may have duplicate dates across tickers)
    containing ``Close``, ``Volume``, ``Return_5d``, ``RVOL``, ``RSI_14``, and
    ``ATR_14`` (plus optional ``Ticker`` for sector relative strength).
    """
    out = df.copy()
    close = out["Close"].astype(float)
    volume = out["Volume"].astype(float).clip(lower=0.0)
    atr = out["ATR_14"].astype(float)
    ret5 = out["Return_5d"].astype(float)

    out["Log_Value_IDR"] = np.log1p(close.clip(lower=0.0) * volume)
    atr_ratio = (atr / close.replace(0.0, np.nan)).fillna(0.0)
    out["Volatility_Norm_Return_5d"] = ret5 / (atr_ratio + 1e-4)

    has_multi_per_date = (
        isinstance(out.index, pd.DatetimeIndex) and out.index.has_duplicates
    )

    if has_multi_per_date:
        grp = out.groupby(level=0)
        out["CS_Rank_Return_5d"] = grp["Return_5d"].rank(pct=True).fillna(0.5)
        out["CS_Rank_RVOL"] = grp["RVOL"].rank(pct=True).fillna(0.5)
        out["CS_Rank_RSI_14"] = grp["RSI_14"].rank(pct=True).fillna(0.5)
        out["CS_Rank_Value_IDR"] = grp["Log_Value_IDR"].rank(pct=True).fillna(0.5)
        out["Market_Breadth_5d"] = (
            out["Return_5d"].gt(0.0).astype(float).groupby(level=0).transform("mean").fillna(0.5)
        )
    elif len(out) > 1:
        out["CS_Rank_Return_5d"] = out["Return_5d"].rank(pct=True).fillna(0.5)
        out["CS_Rank_RVOL"] = out["RVOL"].rank(pct=True).fillna(0.5)
        out["CS_Rank_RSI_14"] = out["RSI_14"].rank(pct=True).fillna(0.5)
        out["CS_Rank_Value_IDR"] = out["Log_Value_IDR"].rank(pct=True).fillna(0.5)
        out["Market_Breadth_5d"] = float(out["Return_5d"].gt(0.0).mean())
    else:
        for col in [
            "CS_Rank_Return_5d",
            "CS_Rank_RVOL",
            "CS_Rank_RSI_14",
            "CS_Rank_Value_IDR",
            "Market_Breadth_5d",
        ]:
            out[col] = 0.5

    # Sector relative strength (Return_5d minus same-date sector mean)
    if "Ticker" in out.columns and (has_multi_per_date or len(out) > 1):
        sectors = out["Ticker"].astype(str).map(get_ticker_sector)
        if has_multi_per_date:
            sec_mean = (
                pd.DataFrame({"_dt": out.index, "_sec": sectors.values, "_r5": ret5.values})
                .groupby(["_dt", "_sec"])["_r5"]
                .transform("mean")
                .to_numpy()
            )
        else:
            sec_mean = (
                pd.DataFrame({"_sec": sectors.values, "_r5": ret5.values})
                .groupby("_sec")["_r5"]
                .transform("mean")
                .to_numpy()
            )
        out["Sector_Rel_Return_5d"] = pd.Series(
            ret5.to_numpy() - sec_mean, index=out.index
        ).fillna(0.0)
    else:
        out["Sector_Rel_Return_5d"] = 0.0

    return out
