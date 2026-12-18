import numpy as np
import pandas as pd

from src.features.cross_sectional import (
    CROSS_SECTIONAL_COLS,
    add_cross_sectional_features,
)
from src.features.labels import add_triple_barrier_label, compute_triple_barrier_label


def test_triple_barrier_tp_before_sl():
    dates = pd.bdate_range("2025-01-01", periods=8)
    df = pd.DataFrame(
        {
            "Open": [100, 100, 101, 102, 100, 100, 100, 100],
            "High": [100, 101, 104, 102, 100, 100, 100, 100],
            "Low": [100, 99.5, 100, 100, 99.5, 99.5, 99.5, 99.5],
            "Close": [100, 100.5, 103, 101, 100, 100, 100, 100],
        },
        index=dates,
    )
    lbl = compute_triple_barrier_label(df, tp=0.03, sl=0.015, horizon=3)
    # Row 0 enters at Open[1]=100; High[2]=104 >= 103 before any SL <= 98.5 -> 1.0
    assert lbl.iloc[0] == 1.0
    # Trailing `horizon` rows must be NaN
    assert lbl.iloc[-3:].isna().all()


def test_triple_barrier_sl_before_tp_conservative_same_bar():
    dates = pd.bdate_range("2025-01-01", periods=6)
    df = pd.DataFrame(
        {
            "Open": [100, 100, 100, 100, 100, 100],
            "High": [100, 105, 100, 100, 100, 100],
            "Low": [100, 97, 100, 100, 100, 100],
            "Close": [100, 102, 100, 100, 100, 100],
        },
        index=dates,
    )
    out = add_triple_barrier_label(df, tp=0.03, sl=0.015, horizon=2)
    # Row 0 enters at Open[1]=100; bar 1 hits both SL (97<=98.5) and TP (105>=103) -> 0
    assert out["Target"].iloc[0] == 0
    assert len(out) == len(df) - 2


def test_cross_sectional_features_multi_ticker():
    dates = pd.to_datetime(["2025-01-02", "2025-01-02", "2025-01-03", "2025-01-03"])
    df = pd.DataFrame(
        {
            "Close": [1000.0, 2000.0, 1050.0, 1950.0],
            "Volume": [100_000.0, 50_000.0, 200_000.0, 40_000.0],
            "Return_5d": [0.05, -0.01, 0.08, -0.02],
            "RVOL": [2.0, 0.8, 2.5, 0.7],
            "RSI_14": [62.0, 40.0, 65.0, 38.0],
            "ATR_14": [20.0, 40.0, 21.0, 39.0],
        },
        index=dates,
    )
    out = add_cross_sectional_features(df)
    for col in CROSS_SECTIONAL_COLS:
        assert col in out.columns
        assert out[col].notna().all()
    # On 2025-01-02, row 0 has higher Return_5d than row 1
    assert out["CS_Rank_Return_5d"].iloc[0] > out["CS_Rank_Return_5d"].iloc[1]
    assert np.isfinite(out["Log_Value_IDR"]).all()
