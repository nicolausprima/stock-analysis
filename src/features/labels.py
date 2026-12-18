"""Single label helper (S-4): next-session open-to-close.

Label contract (AI-02/AI-03): label(date t) = 1 iff
  (Open[t+1] ... Close[t+1]) intraday return >= threshold,
known only AFTER t+1 close. Serving horizon must match:
"buy at next open, TP +3% intraday".

Both ``src/features/build_features.py`` and ``notebooks/02_Preprocessing.ipynb``
(sel 4) MUST call :func:`add_open_to_close_label` so the two paths cannot drift
(temp ``next_open``/``next_close`` + ``iloc[:-1]`` vs ``Next_Day_*`` + drop).
"""

import pandas as pd

from src.config import PROFIT_THRESHOLD


def compute_open_to_close_label(
    df: pd.DataFrame,
    threshold: float = PROFIT_THRESHOLD,
) -> pd.Series:
    """Return int (0/1) Series; last row NaN (no next bar yet).

    Uses ``Open.shift(-1)`` / ``Close.shift(-1)``; caller drops the
    trailing NaN via :func:`add_open_to_close_label` (never cast NaN to 0).
    """
    next_open = df["Open"].shift(-1)
    next_close = df["Close"].shift(-1)
    ret = (next_close - next_open) / next_open
    label = (ret >= threshold).astype("float")
    label.iloc[-1] = float("nan")  # no future bar -> unlabeled, not 0
    return label.astype("float")


def add_open_to_close_label(
    df: pd.DataFrame,
    threshold: float = PROFIT_THRESHOLD,
) -> pd.DataFrame:
    """Copy ``df`` + ``Target`` col; drop trailing row without future bar."""
    df = df.copy()
    label = compute_open_to_close_label(df, threshold=threshold)
    df["Target"] = (label >= 1.0).astype(int)
    # Last row has no next session: unlabeled, drop (not false-negative 0).
    df = df.iloc[:-1].copy()
    return df


def compute_triple_barrier_label(
    df: pd.DataFrame,
    tp: float = PROFIT_THRESHOLD,
    sl: float = 0.015,
    horizon: int = 5,
) -> pd.Series:
    """Triple-barrier label: enter at Open[t+1], exit over t+1..t+horizon.

    Returns float Series (1.0 if TP hit strictly before SL, 0.0 otherwise,
    NaN for the trailing ``horizon`` rows that lack a complete future window).
    Conservative tie-break: if both TP and SL are touched in the same bar,
    label is 0.0.
    """
    n = len(df)
    out = pd.Series(float("nan"), index=df.index, dtype="float")
    if n <= horizon or horizon < 1:
        return out

    opens = df["Open"].to_numpy(dtype=float)
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)

    for i in range(n - horizon):
        entry = opens[i + 1]
        if not (entry > 0):
            continue
        tp_price = entry * (1.0 + tp)
        sl_price = entry * (1.0 - sl)
        label = 0.0
        for j in range(i + 1, i + 1 + horizon):
            hit_sl = lows[j] <= sl_price
            hit_tp = highs[j] >= tp_price
            if hit_sl:
                label = 0.0
                break
            if hit_tp:
                label = 1.0
                break
        out.iloc[i] = label
    return out


def add_triple_barrier_label(
    df: pd.DataFrame,
    tp: float = PROFIT_THRESHOLD,
    sl: float = 0.015,
    horizon: int = 5,
) -> pd.DataFrame:
    """Copy ``df`` + ``Target`` col using triple-barrier; drop incomplete tail."""
    df = df.copy()
    label = compute_triple_barrier_label(df, tp=tp, sl=sl, horizon=horizon)
    valid = label.notna()
    df = df.loc[valid].copy()
    df["Target"] = label.loc[valid].astype(int)
    return df
