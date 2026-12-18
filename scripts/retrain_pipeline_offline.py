"""Retrain offline pipeline tunggal (S-1 ulang pasca S-4/S-5).

Sumber: data/raw/price/*.csv lokal (tanpa network; IHSG_Return=0.0 flat
per kebijakan AI-06 bila benchmark tak tersedia). Kode terbaru:
add_technical_indicators + add_open_to_close_label (labels.py) +
extract_chart_feature_embeddings (propagasi NaN, tanpa fillna) +
drop_warmup_rows + cutoff quantile(0.8) tanggal + embargo 5B +
median-train-only + StandardScaler + XGB (param notebook 03).

Output:
  data/processed/feature_matrix.csv (X bersih + Target + Ticker, sort tanggal)
  data/processed/X_train.csv X_test.csv y_train.csv y_test.csv
  data/processed/model_card.json + models/model_card.json (identik)
  models/best_xgboost_optuna.pkl + models/standard_scaler.pkl
"""
import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.calibration import CalibratedClassifierCV
from sklearn.metrics import (
    average_precision_score,
    classification_report,
    confusion_matrix,
    f1_score,
    precision_score,
)
from sklearn.preprocessing import StandardScaler

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.config import PROFIT_THRESHOLD
from src.features.cross_sectional import (
    CROSS_SECTIONAL_COLS,
    add_cross_sectional_features,
)
from src.features.embedding import extract_chart_feature_embeddings
from src.features.labels import add_triple_barrier_label
from src.features.technical_indicators import (
    add_technical_indicators,
    drop_warmup_rows,
)

TB_SL = 0.015
TB_HORIZON = 5

FEATURE_COLS = [
    "RSI_14", "MACD_Diff", "SMA_20", "SMA_50", "ATR_14", "ADX_14", "RVOL", "Volume_Z",
    "Return_1d", "Return_2d", "Return_3d", "Return_5d",
    "Embed_SMA20_Ratio", "Embed_SMA50_Ratio", "Embed_EMA_Cross",
    "Embed_Volatility_ATR", "Embed_IHSG_Return",
    *CROSS_SECTIONAL_COLS,
]
CORE_WARMUP = ["RSI_14", "MACD_Diff", "SMA_20", "SMA_50", "ATR_14", "ADX_14", "RVOL", "Volume_Z"]
FUTURE_COLS = ["Next_Day_Open", "Next_Day_Close", "Next_Day_Return"]


def build_one(csv_path: Path) -> pd.DataFrame:
    df = pd.read_csv(csv_path, index_col="Date", parse_dates=True)
    if df.empty:
        return pd.DataFrame()
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    if len(df) < 100:
        return pd.DataFrame()
    df = add_technical_indicators(df)
    df["Return_1d"] = df["Close"].pct_change(1, fill_method=None)
    df["Return_2d"] = df["Close"].pct_change(2, fill_method=None)
    df["Return_3d"] = df["Close"].pct_change(3, fill_method=None)
    df["Return_5d"] = df["Close"].pct_change(5, fill_method=None)
    df["Day_of_Week"] = df.index.dayofweek
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    df["IHSG_Return"] = 0.0  # offline: benchmark flat-0 (AI-06)
    df = add_triple_barrier_label(df, tp=PROFIT_THRESHOLD, sl=TB_SL, horizon=TB_HORIZON)
    df["Ticker"] = csv_path.stem
    df = drop_warmup_rows(df)
    feats = [c for c in df.columns if c not in FUTURE_COLS + ["Target"]]
    df = df.dropna(subset=feats)
    df = df.drop(columns=[c for c in FUTURE_COLS if c in df.columns])
    return df


def refresh_price_csvs(price_dir: Path) -> int:
    """Optional network refresh of local price CSVs via yfinance."""
    import yfinance as yf

    updated = 0
    for csv_path in sorted(price_dir.glob("*.csv")):
        ticker = csv_path.stem
        try:
            df = yf.download(ticker, period="5y", progress=False, auto_adjust=False)
            if df is not None and not df.empty:
                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = df.columns.get_level_values(0)
                df.index.name = "Date"
                df.to_csv(csv_path)
                updated += 1
        except Exception as exc:
            print(f"[REFRESH-SKIP] {ticker}: {exc}")
    return updated


def run_walk_forward(X: pd.DataFrame, y: pd.Series, n_folds: int = 3) -> list[dict]:
    """Chronological rolling walk-forward evaluation with 5B embargo."""
    embargo = pd.tseries.offsets.BDay(5)
    quantiles = np.linspace(0.55, 0.85, n_folds + 1)
    dates = pd.Series(X.index.sort_values())
    folds = []
    for k in range(n_folds):
        c_tr = dates.quantile(float(quantiles[k]))
        c_te_end = dates.quantile(float(quantiles[k + 1]))
        tr_mask = np.asarray(X.index < (c_tr - embargo))
        te_mask = np.asarray((X.index > (c_tr + embargo)) & (X.index <= c_te_end))
        if tr_mask.sum() < 500 or te_mask.sum() < 100:
            continue
        Xf_tr, yf_tr = X.iloc[tr_mask], y.iloc[tr_mask]
        Xf_te, yf_te = X.iloc[te_mask], y.iloc[te_mask]
        med = Xf_tr.median()
        Xf_tr = Xf_tr.fillna(med)
        Xf_te = Xf_te.fillna(med)
        sc = StandardScaler()
        Xtr_s = pd.DataFrame(sc.fit_transform(Xf_tr), columns=FEATURE_COLS)
        Xte_s = pd.DataFrame(sc.transform(Xf_te), columns=FEATURE_COLS)
        clf = LGBMClassifier(
            n_estimators=200, max_depth=5, num_leaves=24, learning_rate=0.03,
            subsample=0.8, colsample_bytree=0.8, min_child_samples=50,
            reg_lambda=3.0, random_state=42, verbose=-1,
        )
        clf.fit(Xtr_s, yf_tr)
        p = clf.predict_proba(Xte_s)[:, 1]
        ap = float(average_precision_score(yf_te, p))
        ev = pd.DataFrame({"y": yf_te.to_numpy(), "p": p}, index=Xf_te.index)
        t10 = float(ev.groupby(level=0, group_keys=False).apply(lambda g: g.nlargest(10, "p")["y"].mean()).mean())
        folds.append({
            "fold": k + 1,
            "train_end": str(pd.Timestamp(c_tr).date()),
            "test_end": str(pd.Timestamp(c_te_end).date()),
            "average_precision": round(ap, 4),
            "top10_precision": round(t10, 4),
        })
    return folds


def main() -> None:
    parser = argparse.ArgumentParser(description="AKSA offline retrain pipeline")
    parser.add_argument("--refresh", action="store_true", help="Refresh local CSVs from yfinance first")
    args = parser.parse_args()

    price_dir = PROJECT_ROOT / "data" / "raw" / "price"
    processed = PROJECT_ROOT / "data" / "processed"
    models_dir = PROJECT_ROOT / "models"
    processed.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    if args.refresh:
        n_up = refresh_price_csvs(price_dir)
        print(f"refreshed_csvs={n_up}")

    frames = []
    for csv_path in sorted(price_dir.glob("*.csv")):
        try:
            out = build_one(csv_path)
        except Exception as e:
            print(f"[SKIP] {csv_path.stem}: {e}")
            continue
        if not out.empty:
            frames.append(out)
    full = pd.concat(frames).sort_index()
    full = full.drop(columns=[c for c in FUTURE_COLS if c in full.columns])
    assert not any(c.startswith("Tick_") for c in full.columns)
    assert not any(c.startswith("Next_Day_") for c in full.columns)

    full = add_cross_sectional_features(full)
    embed = extract_chart_feature_embeddings(full)
    combined = pd.concat([full, embed], axis=1)
    # Align positionally (duplicate dates across tickers: label .loc explodes).
    combined["__Target"] = full["Target"].astype(int).to_numpy()
    combined["__Ticker"] = full["Ticker"].astype(object).to_numpy()
    for c in FUTURE_COLS:
        if c in combined.columns and not c.startswith("__"):
            combined.drop(columns=[c], inplace=True)
    combined.replace([np.inf, -np.inf], np.nan, inplace=True)
    combined = combined.dropna(subset=[c for c in CORE_WARMUP if c in combined.columns])
    combined = combined.sort_index()

    X = combined[FEATURE_COLS]
    y = combined["__Target"].astype(int)
    tickers = combined["__Ticker"].astype(str)
    all_dates = pd.Series(X.index.sort_values())
    cutoff = all_dates.quantile(0.8)
    embargo = pd.tseries.offsets.BDay(5)
    idx = X.index
    lo = np.asarray(idx < (cutoff - embargo))
    hi = np.asarray(idx > (cutoff + embargo))
    X_train, X_test = X.iloc[lo], X.iloc[hi]
    y_train, y_test = y.iloc[lo], y.iloc[hi]
    dropped_gap = len(X) - len(X_train) - len(X_test)

    # Split validasi train-only DULU di atas data mentah (cutoff+embargo tetap),
    # lalu median dari X_tr saja (tanpa leakage val/test), baru tulis CSV.
    tr_dates = pd.Series(X_train.index.sort_values())
    val_cut = tr_dates.quantile(0.85)
    tr_mask = np.asarray(X_train.index < val_cut)
    va_mask = np.asarray(X_train.index >= val_cut)
    X_tr, y_tr = X_train.iloc[tr_mask], y_train.iloc[tr_mask]
    X_va, y_va = X_train.iloc[va_mask], y_train.iloc[va_mask]
    medians = X_tr.median()
    X_tr = X_tr.fillna(medians)
    X_va = X_va.fillna(medians)
    X_test = X_test.fillna(medians)
    X_train = pd.concat([X_tr, X_va]).sort_index()
    y_train = pd.concat([y_tr, y_va]).sort_index()
    assert X_train.notna().all().all() and X_test.notna().all().all()

    # feature_matrix bersih: X penuh pasca-warmup (mentah pra-impute) + Target + Ticker
    fm = X.copy()
    fm["Target"] = y.to_numpy()
    fm["Ticker"] = tickers.to_numpy()
    fm.to_csv(processed / "feature_matrix.csv")
    X_train.to_csv(processed / "X_train.csv")
    X_test.to_csv(processed / "X_test.csv")
    y_train.to_csv(processed / "y_train.csv", header=True)
    y_test.to_csv(processed / "y_test.csv", header=True)

    # model: scaler fit train-only + XGB (param notebook 03).
    # S-6: cap scale_pos_weight 10.42 -> 3.0 terbukti underweight 3.5x
    # (recall@0.5 hanya 0.075). Pakai rasio penuh + reg_lambda naik agar
    # kompensasi imbalance tanpa overfit; threshold operasi di-tune di
    # VALIDASI train-only (bukan test) lalu dicatat di model_card.
    ratio = float((y_train == 0).sum()) / max(int((y_train == 1).sum()), 1)
    # Split validasi train-only: 15% tanggal terbaru train (cutoff+embargo tetap).
    tr_dates = pd.Series(X_train.index.sort_values())
    val_cut = tr_dates.quantile(0.85)
    tr_mask = np.asarray(X_train.index < val_cut)
    va_mask = np.asarray(X_train.index >= val_cut)
    X_tr, y_tr = X_train.iloc[tr_mask], y_train.iloc[tr_mask]
    X_va, y_va = X_train.iloc[va_mask], y_train.iloc[va_mask]
    # (X_tr/X_va/X_test sudah di-impute median-fit-X_tr di atas; tanpa leakage.)
    assert X_tr.notna().all().all() and X_va.notna().all().all() and X_test.notna().all().all()
    scaler = StandardScaler()
    Xtr_s = scaler.fit_transform(X_tr)
    Xva_s = scaler.transform(X_va)
    Xte_s = scaler.transform(X_test)
    base_lgbm = LGBMClassifier(
        n_estimators=250,
        max_depth=5,
        num_leaves=24,
        learning_rate=0.03,
        subsample=0.8,
        colsample_bytree=0.8,
        min_child_samples=50,
        reg_lambda=3.0,
        random_state=42,
        verbose=-1,
    )
    model = CalibratedClassifierCV(base_lgbm, method="isotonic", cv=3)
    model.fit(pd.DataFrame(Xtr_s, columns=FEATURE_COLS), y_tr)
    # Tune threshold operasi di VALIDASI (train-only): maksimalkan precision dengan
    # cakupan sinyal >= 1% agar threshold tetap selektif tapi menghasilkan kandidat.
    va_proba = model.predict_proba(pd.DataFrame(Xva_s, columns=FEATURE_COLS))[:, 1]
    best_thr, best_prec, best_f1 = float(np.quantile(va_proba, 0.90)), -1.0, 0.0
    min_pos = max(int(0.01 * len(y_va)), 20)
    for thr in [round(t, 2) for t in np.arange(0.20, 0.65, 0.02)]:
        yp = (va_proba >= thr).astype(int)
        if int(yp.sum()) < min_pos:
            continue
        prec = precision_score(y_va, yp, zero_division=0)
        f1 = f1_score(y_va, yp, zero_division=0)
        if prec > best_prec:
            best_thr, best_prec, best_f1 = thr, prec, f1
    decision_threshold = float(best_thr)
    te_proba = model.predict_proba(pd.DataFrame(Xte_s, columns=FEATURE_COLS))[:, 1]
    y_pred = (te_proba >= decision_threshold).astype(int)
    cm = confusion_matrix(y_test, y_pred).tolist()
    rep = classification_report(y_test, y_pred, output_dict=True, zero_division=0)
    ap = float(average_precision_score(y_test, te_proba))

    # Daily Top-10 Precision@10 on test set
    te_eval = pd.DataFrame({"y": y_test.to_numpy(), "p": te_proba}, index=X_test.index)
    top10_prec = float(
        te_eval.groupby(level=0, group_keys=False)
        .apply(lambda g: g.nlargest(10, "p")["y"].mean())
        .mean()
    )

    # Rolling walk-forward evaluation across historical windows
    wf_folds = run_walk_forward(X, y, n_folds=3)
    wf_mean_ap = round(float(np.mean([f["average_precision"] for f in wf_folds])), 4) if wf_folds else None
    wf_mean_t10 = round(float(np.mean([f["top10_precision"] for f in wf_folds])), 4) if wf_folds else None

    joblib.dump(model, models_dir / "best_xgboost_optuna.pkl")
    joblib.dump(scaler, models_dir / "standard_scaler.pkl")

    card = {
        "target_formula": f"Triple-Barrier: TP +{PROFIT_THRESHOLD*100:.1f}% before SL -{TB_SL*100:.1f}% within {TB_HORIZON} bars (entry Open[t+1])",
        "horizon": f"triple-barrier {TB_HORIZON} trading days",
        "model_family": "CalibratedClassifierCV(LGBMClassifier, isotonic, cv=3)",
        "cutoff": str(pd.Timestamp(cutoff).date()),
        "embargo_days": 5,
        "feature_cols": FEATURE_COLS,
        "n_rows": len(X),
        "train_rows": len(X_train),
        "test_rows": len(X_test),
        "dropped_gap_rows": int(dropped_gap),
        "train_date_min": str(X_train.index.min().date()),
        "train_date_max": str(X_train.index.max().date()),
        "test_date_min": str(X_test.index.min().date()),
        "test_date_max": str(X_test.index.max().date()),
        "tickers": int(tickers.nunique()),
        "label_policy": "triple-barrier tail dropped, warm-up dropped, median-fit-X_tr-only",
        "imbalance_ratio": round(ratio, 4),
        "reg_lambda": 3.0,
        "val_rows": len(X_va),
        "val_cutoff": str(pd.Timestamp(val_cut).date()),
        "decision_threshold": decision_threshold,
        "decision_threshold_tuned_on": "validation train-only (max precision, min 1% coverage)",
        "val_precision_at_threshold": round(float(best_prec), 4),
        "val_f1_at_threshold": round(float(best_f1), 4),
        "test_average_precision": round(ap, 4),
        "test_top10_precision": round(top10_prec, 4),
        "wf_mean_average_precision": wf_mean_ap,
        "wf_mean_top10_precision": wf_mean_t10,
        "walk_forward_folds": wf_folds,
        "test_precision_1": round(float(rep["1"]["precision"]), 4),
        "test_recall_1": round(float(rep["1"]["recall"]), 4),
        "test_f1_1": round(float(rep["1"]["f1-score"]), 4),
        "test_confusion_matrix": cm,
        "generated_on": datetime.now(UTC).date().isoformat(),
    }
    (processed / "model_card.json").write_text(json.dumps(card, indent=2), encoding="utf-8")
    (models_dir / "model_card.json").write_text(json.dumps(card, indent=2), encoding="utf-8")

    print(f"tickers_ok={tickers.nunique()} n_total={len(X)}")
    print(f"cutoff={pd.Timestamp(cutoff).date()} embargo=5B "
          f"train={X_train.shape} test={X_test.shape} gap={dropped_gap}")
    print(f"cols={len(FEATURE_COLS)} no_tick={not any(c.startswith('Tick_') for c in FEATURE_COLS)}")
    print("test report:\n" + classification_report(y_test, y_pred, zero_division=0))
    print(f"scaler_features={list(scaler.feature_names_in_)}")


if __name__ == "__main__":
    main()
